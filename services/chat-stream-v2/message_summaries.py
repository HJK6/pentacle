"""The receiving agent's short summary of one long operator message, and its one reminder."""

from functools import partial
from hashlib import sha256
import json
import logging
import re
import sqlite3
from typing import NamedTuple

from outbound_notices import NoticeDecision, ensure_notice_marker
from retention import RetentionError
from send_metadata import SummaryRule, has_summary_request, message_reference, summary_request_block
from session_names import is_direct_stream
import thread_home_route
import thread_leads as leads
import thread_registry
import thread_reply_duty as duty
import thread_tags as tags

log = logging.getLogger(__name__)
SAVE = "message.summary.save"
SHOW = "message.summary.show"
ACTIONS = frozenset({SAVE, SHOW})
FRAME = "message.summary"
REMINDER = "message_summary_reminder"
STALE = "message_summary_reminder_stale"
MESSAGE = "message"
SOURCE_ERRORS = (RetentionError, sqlite3.Error, OSError)
_LIST_MARK = re.compile(r"(?:[-*+•‣◦⁃–—]|\d{1,3}[.)])(?:\s+|$)")


def initialize(conn):
    # `sources` is a JSON list of references, so a later kind can cover several messages.
    # `shown_in` is the reference of a thread message in the chat that received it and shows it too.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_message_summaries (
        summary_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, sources TEXT NOT NULL,
        revision INTEGER NOT NULL, text TEXT NOT NULL,
        shown_in TEXT, author_stream_id TEXT NOT NULL, author_generation TEXT NOT NULL,
        saved_at TEXT NOT NULL, replaced_at TEXT,
        UNIQUE(kind,sources,revision))""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_message_summaries_live
        ON v2_message_summaries(kind,sources) WHERE replaced_at IS NULL""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_message_summaries_shown
        ON v2_message_summaries(shown_in) WHERE replaced_at IS NULL""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_message_summary_reminders (
        stream_id TEXT NOT NULL, message_id TEXT NOT NULL, notice_id TEXT UNIQUE NOT NULL,
        recipient_stream_id TEXT NOT NULL, owner TEXT NOT NULL, claimed_at TEXT NOT NULL,
        PRIMARY KEY(stream_id,message_id))""")


def rule(conn, composite_stream):
    if tags.setting(conn, tags.MESSAGE_SUMMARY) != "on":
        return None
    return SummaryRule(int(tags.setting(conn, tags.MESSAGE_SUMMARY_MIN)), composite_stream)


def _key(reference):
    return json.dumps([reference])


def _live(conn, reference):
    return conn.execute("""SELECT * FROM v2_message_summaries
        WHERE kind=? AND sources=? AND replaced_at IS NULL""",
        (MESSAGE, _key(reference))).fetchone()


def _public(row):
    return {"text": row["text"], "revision": row["revision"]}


# -- history ---------------------------------------------------------------


def _saved(conn, references):
    """The saved summary of each message named here."""
    rows = conn.execute("""SELECT * FROM v2_message_summaries WHERE kind=? AND replaced_at IS NULL
        AND sources IN (SELECT value FROM json_each(?))""", (MESSAGE, json.dumps([_key(value) for value in references])))
    return {json.loads(row["sources"])[0]: _public(row) for row in rows}


def _saved_in_chat(conn, references):
    """Also a thread message under the reference it has in the chat that received it."""
    rows = conn.execute("""SELECT * FROM v2_message_summaries WHERE replaced_at IS NULL
        AND shown_in IN (SELECT value FROM json_each(?))""", (json.dumps(references),))
    return {row["shown_in"]: _public(row) for row in rows} | _saved(conn, references)


async def annotate_history(store, stream, events):
    """Add each saved summary to its USER event. History never fails for one."""
    if store.summary_rule is None:
        return events
    names = {index: message_reference(stream, message_id) for index, event in enumerate(events)
             if event.get("kind") == "USER" and (message_id := event.get("message_id") or event.get("request_id"))}
    if not names:
        return events
    try:
        saved = await store.read_feature(lambda conn: _saved_in_chat(conn, list(names.values())), deadline_s=1.0)
    except (TimeoutError, *SOURCE_ERRORS):
        log.warning("message summaries unavailable stream=%s", stream, exc_info=True)
        return events
    return [{**event, "summary": saved[names[index]]} if names.get(index) in saved else event
            for index, event in enumerate(events)]


def annotate_rows(conn, store, rows):
    """Add each saved summary to the row of its own message, given as (reference, row)."""
    if store.summary_rule is None:
        return
    try:
        saved = _saved(conn, [reference for reference, _ in rows])
    except SOURCE_ERRORS:
        log.warning("message summaries unavailable for a thread", exc_info=True)
        return
    for reference, row in rows:
        if reference in saved:
            row["summary"] = saved[reference]


def annotate_timeline(conn, store, rows):
    annotate_rows(conn, store, [
        (message_reference(row["subject_stream"], row["subject_id"]), row) for row in rows
        if row["subject_kind"] in ("operator_message", "direct_message") and row["author"] == "operator"])


def work_request(conn, composite_stream, route):
    """The summary request in a lead's read of one thread message, until a summary is saved."""
    try:
        reference = message_reference(route["stream_id"], route["input_identity"])
        block = summary_request_block(route["body"], reference, rule(conn, composite_stream))
        if block and _live(conn, reference) is None:
            return {"summary_request": block.strip()}
    except SOURCE_ERRORS:
        # The lead still gets the message, which has no other delivery.
        log.warning("message summary request unavailable stream=%s", route["stream_id"], exc_info=True)
    return {}


# -- saving ----------------------------------------------------------------


def _receipt(conn, chat, message_id, stream):
    """The newest delivered or possibly delivered receipt in this chat, if it asked about this stream's message.

    A repeat of another send reached no agent, so it is not a message of its own.
    """
    from store import _send_is_alias

    rows = tags.receipt_rows(conn, message_id, chat).fetchall()
    if rows and rows[-1]["state"] != "not_landed" and not _send_is_alias(rows[-1]):
        request = json.loads(rows[-1]["meta_json"] or "{}").get("_summary_request")
        return rows[-1] if request and request["stream"] == stream else None


def _route(conn, stream, message_id):
    """The operator message with this ID in the assistant chat or in one thread."""
    return conn.execute(f"""SELECT * FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?
        AND actor_stream_id LIKE 'operator:%'""", (stream, message_id)).fetchone()


def _assigned(conn, route, actor, generation):
    """The thread's current assignment for this one message, also after a merge or a split."""
    try:
        lead = leads.current_assignment(conn, route["stream_id"].removeprefix("thread:"), route["input_request_id"],
                                        settling=True)
    except ValueError:
        return False
    return (lead is not None and (lead["stream_id"], lead["generation"]) == (actor, generation)
            and leads.seat_active(conn, actor, generation))


def _delivery_holder(conn, source, message_id, actor, generation, *, home):
    # A final closes the reply, but the holder may still owe a summary.
    row = duty.held(conn, source, message_id)
    if row is None or (row["lead_stream_id"], row["lead_generation"]) != (actor, generation):
        return False
    return not home or leads.lead_may_read(
        conn, actor, generation, thread_registry.canonical_thread_id(conn, row["thread_id"]))


def _leads(conn, route, actor, generation):
    if route["stream_id"].startswith("thread:"):
        return _assigned(conn, route, actor, generation)
    source, message_id = route["stream_id"], route["input_identity"]
    mark = thread_home_route.saved(conn, source, message_id)
    if mark:
        # Home keeps its own tag even when the duty moves to another thread.
        return bool(mark["admitted_at"]) and _delivery_holder(conn, source, message_id, actor, generation, home=True)
    targets = tags.live_tags(conn, ("operator_message", source, message_id))
    return any(leads.lead_may_read(conn, actor, generation, thread_registry.canonical_thread_id(conn, identity))
               for kind, identity in targets if kind == "thread")


def _message(conn, ledger, reference, role, actor, generation):
    """Find the message a reference names, if this seat may summarize it, as (stream, ID, his words, receiving chat)."""
    message_id, _, stream = reference.partition("@")
    if stream == actor:
        receipt = _receipt(conn, actor, message_id, stream)
        if receipt is not None:
            return stream, message_id, receipt["display_text"], None
    else:
        route = _route(conn, stream, message_id)
        if route is not None and (route["route_target"] == actor or role == "desk" and stream == ledger.composite_stream
                                  or _leads(conn, route, actor, generation)):
            return stream, message_id, route["body"], route["route_target"] if stream.startswith("thread:") else None
    raise ValueError("message_summary_unknown: this seat has no message with that reference")


def normalize(value):
    if not isinstance(value, str):
        raise ValueError("message_summary_empty")
    lines = (_LIST_MARK.sub("", line.strip(), count=1).strip() for line in value.splitlines())
    text = "\n".join(line for line in lines if line)
    if not text:
        raise ValueError("message_summary_empty")
    return text


def _save(conn, ledger, args, role, actor, generation):
    limits = rule(conn, ledger.composite_stream)
    if limits is None:
        raise ValueError("message_summary_disabled")
    replace = args.get("replace", False)
    if not isinstance(replace, bool):
        raise ValueError("bad_request")
    stream, message_id, words, other = _message(conn, ledger, args["reference"], role, actor, generation)
    if len(words) < limits.min_characters:
        raise ValueError("message_summary_short: the message is under the summary length")
    reference = message_reference(stream, message_id)
    current = _live(conn, reference)
    text = normalize(args.get("text"))
    if current is not None and (current["text"] == text or current["author_stream_id"] != actor and not replace):
        return _result(reference, current, changed=False), ()
    if len(text) >= len(words):
        raise ValueError("message_summary_too_long: it must be shorter than the message")
    now = tags.timestamp()
    if current is not None:
        conn.execute("UPDATE v2_message_summaries SET replaced_at=? WHERE summary_id=?", (now, current["summary_id"]))
    conn.execute("""INSERT INTO v2_message_summaries
        (kind,sources,revision,text,shown_in,author_stream_id,author_generation,saved_at)
        VALUES (?,?,?,?,?,?,?,?)""",
        (MESSAGE, _key(reference), current["revision"] + 1 if current else 1, text,
         message_reference(other, message_id) if other else None, actor, generation, now))
    saved = _live(conn, reference)
    # Private chats get no pushed frame, as for their replies.
    streams = [value for value in (stream, other) if value and not is_direct_stream(value)]
    if stream.startswith("thread:"):
        from thread_direct import audience
        if audience(conn, stream.removeprefix("thread:")):
            streams = []
    return _result(reference, saved, changed=True), [
        {"type": FRAME, "stream_id": value, "message_id": message_id, "summary": _public(saved)} for value in streams]


def _result(reference, row, *, changed):
    lead = "Saved" if changed else "Kept the summary already saved"
    return {"reference": reference, "summary": _public(row), "author_stream_id": row["author_stream_id"],
            "saved_at": row["saved_at"], "changed": changed,
            "text": f"{lead} by {row['author_stream_id']} (revision {row['revision']})\n{row['text']}"}


def _show(conn, ledger, args, role, actor, generation):
    if rule(conn, ledger.composite_stream) is None:
        raise ValueError("message_summary_disabled")
    stream, message_id, _, _ = _message(conn, ledger, args["reference"], role, actor, generation)
    reference = message_reference(stream, message_id)
    rows = [{name: row[name] for name in ("revision", "text", "author_stream_id", "saved_at", "replaced_at")}
            for row in conn.execute("""SELECT * FROM v2_message_summaries WHERE kind=? AND sources=?
                                       ORDER BY revision DESC""", (MESSAGE, _key(reference)))]
    lines = [f"Revision {row['revision']} by {row['author_stream_id']} at {row['saved_at']}\n{row['text']}" for row in rows]
    return {"reference": reference, "revisions": rows, "text": "\n\n".join(lines) or "No summary saved."}


async def request(ledger, action, args, auth):
    from thread_ledger import UNAUTHORIZED, _actor_role

    if not isinstance(args.get("reference"), str) or not args["reference"]:
        raise ValueError("bad_request")

    def seat(conn):
        role, actor, generation = _actor_role(conn, ledger.composite, ledger.server, auth)
        if role == "operator":
            raise ValueError(UNAUTHORIZED)
        return role, actor, generation

    def save(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return _save(conn, ledger, args, *seat(conn))

    try:
        if action == SHOW:
            return await ledger.store.read_feature(lambda conn: _show(conn, ledger, args, *seat(conn)), slow=True)
        result, frames = await ledger.write(save)
    except SOURCE_ERRORS as exc:
        raise ValueError("thread_ledger_source_unavailable") from exc
    for frame in frames:
        try:
            await ledger.server.broadcast(frame)
        except Exception:
            # The summary is saved; an open chat reads it with its next history page.
            log.warning("message summary push failed stream=%s", frame["stream_id"], exc_info=True)
    return result


# -- the one reminder ------------------------------------------------------


class Frontier(NamedTuple):
    """The last row of each source when this daemon started. Earlier messages get no reminder."""
    receipts: int
    routes: int
    copies: int
    notices: int


def frontier(conn):
    def last(table, column="rowid"):
        return conn.execute(f"SELECT coalesce(max({column}),0) FROM {table}").fetchone()[0]
    return Frontier(tags.send_receipt_high_water(conn), last(tags.ROUTE_TABLE),
                    last("v2_thread_lead_deliveries", "sequence"), last("v2_outbound_notices"))


def _open(conn, source, message_id):
    """No summary is saved and no reminder was claimed."""
    return (_live(conn, message_reference(source, message_id)) is None and conn.execute(
        "SELECT 1 FROM v2_message_summary_reminders WHERE stream_id=? AND message_id=?",
        (source, message_id)).fetchone() is None)


def _owes(conn, ledger, source, message_id, owner, stream, generation):
    """The seat fixed for this message still has it."""
    if owner == "lead":
        return _delivery_holder(conn, source, message_id, stream, generation,
                                home=thread_home_route.marked(conn, source, message_id))
    if owner == "work":
        saved = _route(conn, source, message_id)
        return saved is not None and _assigned(conn, saved, stream, generation)
    if owner == "desk":
        desk = ledger.composite.owed.binding(conn) if ledger.composite is not None else {}
        return (desk.get("stream_id"), desk.get("generation")) == (stream, generation)
    return True


def _proof_event(conn, stream, request_id):
    """The USER event that consumed this send, or None while it only waits in the provider queue."""
    found = None
    for row in tags.receipt_rows(conn, request_id, stream):
        proof = json.loads(row["meta_json"] or "{}").get("_input_proof") or {}
        found = proof.get("proof_event_id") or found
    return found


def _ordinary(conn, stream, generation, since):
    for row in conn.execute(f"""SELECT DISTINCT request_id,json_extract(meta_json,'$._summary_request.stream') AS source
            FROM {tags.RECEIPT_TABLE} WHERE to_stream_id=?
            AND rowid>? AND actor_trusted=1 AND actor_stream_id LIKE 'operator:%'
            AND coalesce(reason,'') NOT LIKE 'coalesced_replay:%'
            AND json_extract(meta_json,'$._summary_request') IS NOT NULL
            AND json_extract(meta_json,'$._input_proof.proof_generation')=?""",
            (stream, since.receipts, generation)).fetchall():
        message_id, source = row["request_id"], row["source"]
        if not _open(conn, source, message_id) or _receipt(conn, stream, message_id, source) is None:
            continue
        event = _proof_event(conn, stream, message_id)
        if event is not None:
            yield source, message_id, "chat", event


def _desk(conn, ledger, stream, generation, since, limits, final):
    for route in conn.execute(f"""SELECT * FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND rowid>?
            AND delivery_state='landed' AND actor_stream_id LIKE 'operator:%' AND length(body)>=?""",
            (ledger.composite_stream, since.routes, limits.min_characters)).fetchall():
        payload = json.loads(route["route_json"] or "{}")
        envelope = payload.get("direct_envelope")
        if (envelope and not has_summary_request(envelope["wire_body"])
                or not _open(conn, route["stream_id"], route["input_identity"])):
            continue
        # The recorded duty fixes the seat, also after the lead returned it.
        if conn.execute("""SELECT 1 FROM v2_thread_lead_deliveries WHERE stream_id=? AND message_id=? AND duty='lead'""",
                        (route["stream_id"], route["input_identity"])).fetchone():
            continue
        event = None
        if (route["route_target"], route["route_target_generation"]) == (stream, generation):
            event = _proof_event(conn, stream, route["dispatch_id"])
            rows = tags.receipt_rows(conn, route["dispatch_id"], stream).fetchall()
            if event is None and rows and rows[-1]["reason"] == "provider_queued":
                continue
        if event is None:
            # A successor holds the text its predecessor received.
            landed = duty.landed_at(payload)
            if landed is None or landed > tags.instant(final["event_ts"]).timestamp():
                continue
        yield route["stream_id"], route["input_identity"], "desk", event


def _lead(conn, stream, generation, since, limits):
    from thread_status_reminders import _tell_event

    for row in conn.execute(f"""SELECT d.stream_id,d.message_id,d.notice_id FROM v2_thread_lead_deliveries d
            JOIN {tags.ROUTE_TABLE} r ON r.stream_id=d.stream_id AND r.input_identity=d.message_id
            WHERE d.sequence>? AND d.lead_stream_id=? AND d.lead_generation=? AND length(r.body)>=?
              AND {duty.HELD}""", (since.copies, stream, generation, limits.min_characters)).fetchall():
        if not _open(conn, row["stream_id"], row["message_id"]):
            continue
        copy = conn.execute("SELECT body FROM v2_outbound_notices WHERE notice_id=?", (row["notice_id"],)).fetchone()
        event = _tell_event(conn, row["notice_id"], stream, generation) if copy and has_summary_request(copy[0]) else None
        if event is not None:
            yield row["stream_id"], row["message_id"], "lead", event


def _work(conn, ledger, stream, generation, since):
    """Thread messages this seat was woken for by reference."""
    from thread_status_reminders import _tell_event
    from thread_work_notice import WORK

    for row in conn.execute("""SELECT notice_id,metadata FROM v2_outbound_notices WHERE recipient_stream_id=?
            AND rowid>? AND notice_id GLOB ? AND delivered_at IS NOT NULL""", (stream, since.notices, WORK + "*")).fetchall():
        _, source, message_id = json.loads(row["metadata"])["thread_subject"]
        saved = _route(conn, source, message_id)
        if (saved is None or not _open(conn, source, message_id)
                or not work_request(conn, ledger.composite_stream, saved)
                or not _assigned(conn, saved, stream, generation)):
            continue
        event = _tell_event(conn, row["notice_id"], stream, generation)
        if event is not None:
            yield source, message_id, "work", event


def _due(conn, ledger, stream, generation):
    """Messages this seat finished a turn on without a summary or an earlier reminder."""
    from thread_status_reminders import FINAL, _events

    limits = rule(conn, ledger.composite_stream)
    if limits is None or not leads.seat_active(conn, stream, generation):
        return []
    birth = leads._seat_conn(conn, stream)["created_at"]
    finals = _events(conn, stream, birth, FINAL, 1)
    if not finals:
        return []
    final, since = finals[0], ledger.summary_frontier
    found = [*_ordinary(conn, stream, generation, since), *_lead(conn, stream, generation, since, limits),
             *_work(conn, ledger, stream, generation, since)]
    if _owes(conn, ledger, None, None, "desk", stream, generation):
        found.extend(_desk(conn, ledger, stream, generation, since, limits, final))
    return [(source, message_id, owner) for source, message_id, owner, event in found
            if event is None or event < final["event_id"]]


def _claim(conn, ledger, stream, generation, due):
    from store_routing import _insert_outbound_notice_conn

    if rule(conn, ledger.composite_stream) is None or not leads.seat_active(conn, stream, generation):
        return
    for source, message_id, owner in due:
        if not _open(conn, source, message_id) or not _owes(conn, ledger, source, message_id, owner, stream, generation):
            continue
        reference = message_reference(source, message_id)
        notice = REMINDER + ":" + sha256(json.dumps([source, message_id]).encode()).hexdigest()
        conn.execute("""INSERT INTO v2_message_summary_reminders
            (stream_id,message_id,notice_id,recipient_stream_id,owner,claimed_at) VALUES (?,?,?,?,?,?)""",
            (source, message_id, notice, stream, owner, tags.timestamp()))
        _insert_outbound_notice_conn(
            conn, notice_id=notice, kind=REMINDER, dedupe_key=notice, tell_id=notice, recipient_stream_id=stream,
            metadata={"root_generation": generation},
            body=ensure_notice_marker(notice, f"Operator message {reference} has no summary yet. Save one now, "
                "one short point per line. This is the only reminder.\n"
                f'agent-orch summary {reference} "<points>"'))


async def turn_ended(ledger, stream, generation):
    if not ledger.available or ledger.store.summary_rule is None:
        return

    def claim(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _claim(conn, ledger, stream, generation, due)

    try:
        due = await ledger.store.read_feature(lambda conn: _due(conn, ledger, stream, generation), slow=True)
        if due:
            await ledger.write(claim)
    except Exception:
        log.warning("message summary reminder check unavailable stream=%s", stream, exc_info=True)


def _reminder_current(conn, ledger, notice_id):
    row = conn.execute("""SELECT r.*,json_extract(n.metadata,'$.root_generation') AS generation
        FROM v2_message_summary_reminders r JOIN v2_outbound_notices n USING(notice_id)
        WHERE notice_id=?""", (notice_id,)).fetchone()
    return (row is not None and rule(conn, ledger.composite_stream) is not None
            and _live(conn, message_reference(row["stream_id"], row["message_id"])) is None
            and leads.seat_active(conn, row["recipient_stream_id"], row["generation"])
            and _owes(conn, ledger, row["stream_id"], row["message_id"], row["owner"],
                      row["recipient_stream_id"], row["generation"]))


def check_input(ledger, conn, tell_id, _delivery):
    """Run under BEGIN IMMEDIATE before the paste, so a late save or return still stops the reminder."""
    from sessions import VerbError

    if not _reminder_current(conn, ledger, tell_id):
        raise VerbError(STALE, STALE, phase="not_started")


def register(outbound, ledger, sessions):
    """One attempt: a reminder that did not go out is dropped, never sent again."""
    async def guard(row):
        if await outbound.store.get_tell_delivery(row["tell_id"]) is not None:
            return None
        if row["attempts"] > 1:
            return NoticeDecision.terminal(STALE, "the reminder is not retried")
        if not ledger.available:
            return NoticeDecision.defer("message_summary_not_ready", "wait for the thread ledger")
        if (sessions.get(row["recipient_stream_id"]) or {}).get("working") is True:
            return NoticeDecision.defer("message_summary_turn_working", "wait for the current turn to finish")
        if await outbound.store.read_feature(lambda conn: _reminder_current(conn, ledger, row["notice_id"])):
            return None
        return NoticeDecision.terminal(STALE, "the summary is saved or no longer due")

    outbound.register_kind(REMINDER, guard=guard, input_check=partial(check_input, ledger))
