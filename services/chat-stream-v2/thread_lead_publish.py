"""Daemon-built chat publications by the verified lead of a thread."""

import logging
import re
from dataclasses import dataclass

from design_links import is_design, require_catalog_link_shape, require_link_content, validate_dashboard_link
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


async def prepare_design(ledger, args, auth):
    """Check a dashboard link and resolve its managed PNG, if any, before the publication transaction takes its digest lock."""
    link = await validate_dashboard_link(args["dashboard_link"], ledger.server._dashboard_catalog_boards)
    publisher = writer(auth)
    ids = args.get("attachment_ids")
    text = args.get("message") if isinstance(args.get("message"), str) else ""
    if not is_design(link):
        # Text and the upload count answer before the thread's own upload rules.
        require_catalog_link_shape(link, text, len(ids) if isinstance(ids, list) else 0)
        if "attachment_ids" not in args:
            # A catalog board link may be text alone.
            return link, []
    if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str) or not ids[0]:
        raise ValueError("thread_post_invalid:attachment_ids")
    attachments = await ledger.server._assistant_publication_attachments(ids, {"stream_id": ledger.composite_stream})
    require_link_content(link, text, attachments)
    attachment = attachments[0]
    uploader = attachment["uploader"]
    if (uploader["auth_kind"] != "seat" or uploader["stream_id"] != publisher["stream_id"]
            or uploader["generation"] != publisher["generation"]):
        raise ValueError("assistant_publish_attachment_unverified")
    attachment["publisher"] = publisher
    return link, attachments


async def prepare_video(ledger, args, auth):
    """Check a film the lead uploaded itself. It is posted like a design's picture, without a link."""
    publisher, ids = writer(auth), args["attachment_ids"]
    videos = ledger.server.chat_videos
    if videos is None or not videos.names(ids):
        raise ValueError("thread_post_invalid:attachment_ids")
    film, = await videos.for_message(ids, ledger.composite_stream, uploader=publisher["stream_id"])
    if film["uploader"]["generation"] != publisher["generation"]:
        raise ValueError("assistant_publish_attachment_unverified")
    film["publisher"] = publisher
    return None, [film]


@dataclass(frozen=True)
class DesignPostDestination:
    composite: str
    stream: str
    created_at: str
    provider: str = "composite"

    def birth(self, conn, stream):
        # Resolved under the same transaction as the thread lead and event insert.
        if stream != self.stream:
            raise ValueError("thread_post_invalid:destination")
        return self.created_at


def design_destination(conn, stream, identity):
    """Use the exact advertised native Chat, or the thread's own ledger projection."""
    from store_assistant_binding import _seat_conn
    import thread_chat

    current = thread_registry._show(conn, stream, identity)
    thread_chat.advertise(conn, current)
    if current.get("chat"):
        chat = current["chat"]
        seat = _seat_conn(conn, chat["stream_id"])
        return DesignPostDestination(stream, chat["stream_id"], seat["created_at"], seat["provider"])
    birth = conn.execute("SELECT created_at FROM v2_thread_events WHERE thread_id=? AND operation='opened'",
                         (identity,)).fetchone()[0]
    return DesignPostDestination(stream, "thread:" + identity, birth)


def record(conn, *, stream, thread, writer, key, message, dispatch_id=None, message_id=None,
           state=None, classified_set=None, status=False, destination=None, stay_active_reason=None,
           promise_flags=None, store=None, design=None, members=None, selector=None):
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
    if message_id is not None:
        payload["reply_to_message_id"] = message_id
    if state is not None:
        raw["response_state"] = state
        payload.update(dispatch_id=dispatch_id, reply_to_message_id=message_id, reply_to_question_id=None,
                       response_state=state, attachment_ids=[], evidence_refs=[])
    if selector:
        ids = sorted(member["input_identity"] for member in members)
        payload.update(reply_set=selector, reply_to_message_ids=ids)
        raw["reply_to_message_ids"] = ids
    if classified_set is not None:
        payload["classified_set"] = classified_set
    if stay_active_reason is not None:
        payload["stay_active_reason"] = stay_active_reason
    event = {
        "stream_id": stream, "provider": "composite", "kind": "ASSIST_TEXT", "text": message,
        "message_id": "publication:" + key, "reply_to_message_id": message_id, "reply_to_question_id": None,
        "publish_kind": kind, "attachments": [], "timestamp": _routing_iso_now(), "raw": raw,
    }
    if selector:
        event["reply_to_message_ids"] = ids
    attachment_ids = []
    if design is not None:
        link, attachments = design
        attachment_ids = [item["upload_id"] for item in attachments]
        carried = {"attachment_ids": attachment_ids, **({} if link is None else {"dashboard_link": link})}
        payload.update(carried)
        raw.update(carried)
        event.update(attachments=attachments)
    if isinstance(destination, DesignPostDestination):
        event["provider"] = destination.provider
    action = None
    if promise_flags:
        owner = destination.composite if destination else stream
        payload, event, action = promises.prepare(
            conn, owner, key, payload, event, promise_flags, writer["stream_id"], writer["generation"], store=store)
    stored = _record_publication_conn(
        conn, stream_id=stream, publication_key=key, dispatch_id=dispatch_id or "",
        reply_to_message_id=message_id, reply_to_question_id=None, publish_kind=kind,
        attachment_ids=attachment_ids, evidence_refs=[], canonical_payload=payload, event=event, destination=destination,
        thread_members=members)
    if action:
        promises.commit(conn, stored, action, promise_flags, writer["stream_id"], writer["generation"], owner=owner)
    return stored


def result_request(args):
    request = args.get("result_for")
    return isinstance(request, str) and re.fullmatch(r"home-(?:forward|input)-[0-9a-f]{64}", request)


def post(conn, stream, args, auth, *, ledger=None, design=None):
    thread_registry.require_enabled(conn)
    fields = data_fields(args)
    request = fields.pop("result_for") if result_request(fields) else None
    flags = promises.fields(fields)
    if request and (flags or fields.get("status") or design is not None or not str(fields.get("message", "")).strip()):
        raise ValueError("home_result_unavailable")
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
    if not isinstance(message, str) or (not message and design is None):
        raise ValueError("thread_post_invalid:message")
    if design is not None and design[0] is None and not message.strip():
        # A thread page that does not know films shows the text alone.
        message = design[1][0]["filename"]
    if not isinstance(status, bool):
        raise ValueError("thread_post_invalid:status")
    for field in fields:
        if field not in {"thread_id", "key", "message", "status"} | promises.REQUEST_FIELDS and not (
                design is not None and field in {"dashboard_link", "attachment_ids"}):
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
    if design is not None:
        import thread_home
        thread_home.require_ordinary(conn, identity)
        if status or flags:
            raise ValueError("thread_post_invalid:" + ("attachment_ids" if design[0] is None else "dashboard_link"))
        binding = ledger.composite.owed.binding(conn)
        desk = (binding.get("stream_id"), binding.get("generation")) == (lead["stream_id"], lead["generation"])
        if (not thread_leads.may_act(conn, lead["stream_id"], lead["generation"])
                or (not desk and (thread_leads.current_lead(conn, identity) != lead
                                  or not thread_leads.lead_may_read(conn, lead["stream_id"], lead["generation"], identity)))):
            raise ValueError("thread_lead_unverified")
    elif direct_action and promises.enabled():
        if not promises.handler(conn, lead["stream_id"], lead["generation"], identity):
            raise ValueError("thread_promise_unavailable")
    elif not thread_leads.lead_may_read(conn, lead["stream_id"], lead["generation"], identity):
        raise ValueError("thread_lead_unverified")
    from thread_home_route import require_issue_post
    require_issue_post(conn, stream, identity, key, lead)
    destination = None
    if not direct_action:
        # The receipt fixes a first delivery's physical stream. A later Chat
        # registration must not relocate an identical retry.
        prior = conn.execute("SELECT stream_id FROM v2_assistant_composite_publications WHERE publication_key=?",
                             (f"thread-post:{identity}:{key}",)).fetchone()
        if prior:
            stream = prior[0]
        else:
            destination = design_destination(conn, stream, identity)
            stream = destination.stream
    elif tags.setting(conn, tags.LEGACY_CUTOFF) == "on":
        destination = promises.destination(conn, ledger, identity, key)
        stream = destination.stream
    try:
        stored = record(conn, stream=stream, thread=thread, writer=lead, key=f"thread-post:{identity}:{key}",
                        message=message, status=status, promise_flags=flags, destination=destination,
                        store=ledger.store if ledger is not None else None, design=design)
    except ValueError as exc:
        if str(exc) == "assistant_publication_idempotency_conflict":
            raise ValueError("thread_post_conflict") from exc
        raise
    if request:
        import home_results
        home_results.link(conn, ledger, identity, lead, request, stored)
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
    return {name: stored[name] for name in ("publication_key", "event_id", "duplicate", "home_event_id", *promises.RECEIPT) if name in stored}
