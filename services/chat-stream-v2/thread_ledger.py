"""Authorized reads, corrections and atomic reconstruction of the thread ledger."""

import asyncio
from collections import Counter
from contextlib import AsyncExitStack, ExitStack, nullcontext
import json
import logging
import re
import shlex
import sqlite3
from typing import Any

from retention import RetentionError
from server import VerbError, request_action_label
from store import FeatureReadTimeout
from store_lifecycle_authority import front_desk_spec
import store_host_transfer
from store_routing import (
    _assistant_actor_conn, _classify_conn, _correct_classification_conn, _filing_status_conn,
    _reconcile_deferred_tag_filing_conn, _routing_iso_now, sync_pending_correction_conn,
    initialize_about_links, correct_about, about_readback, thread_route_id,
)
from store_work_index import effective_membership_ids_conn
from thread_filing import (
    SOURCES, SPEC_CHANGES, initialize_notice_cursor, message_entry, read_page, source_cutoff,
    source_time, spec_change_cursor, unread_spec_changes,
)
from _shared.specs_service import _resolve_specs_memory_root
import thread_delivery_events as delivery
import thread_peer_ingress as peer
import thread_points
import thread_lead_publish
import thread_leads
import thread_labels
import thread_lead_delivery
import thread_reply_duty
import thread_registry
import thread_review
import thread_review_events
import thread_rolling
import thread_direct
import thread_home
import home_setup
import thread_public_append
import thread_direct_answers
import thread_finish_notice
import thread_assets
import thread_organization as organization
import thread_request
import thread_delivery_resolver as resolver
import thread_composite
import thread_record
import start_threads
import thread_staffing
import thread_start
import thread_chat
import thread_answer
import thread_reconciliation
import store_routing as routing
import thread_subscription
import thread_source_events as source_events
import thread_source_audit
import thread_tags as tags
import thread_archive
import thread_turns
import thread_replace
import thread_work
import thread_status
import thread_status_enforcement
import thread_status_reminders
import thread_home_route
import message_summaries

ACTIONS = (frozenset({"tag.add", "tag.remove", "tags", "timeline", "audit", "brief", "setting.get",
                      "setting.set", "rebuild"}) | thread_subscription.ACTIONS | thread_request.ACTIONS
           | thread_registry.ACTIONS | thread_direct.ACTIONS | thread_record.READS | thread_home.READS | thread_status.ACTIONS
           | {thread_archive.ARCHIVE, thread_review.PLACE, thread_review.DUE, thread_work.PREVIEW, thread_record.APPEND, thread_chat.SPAWN, thread_start.START, thread_start.STATUS, thread_answer.READ, thread_answer.PENDING, thread_answer.ANSWER, thread_reconciliation.ACTION,
               *thread_replace.ACTIONS, thread_rolling.ANSWER, thread_home_route.READ, thread_home_route.TAKE_BACK,
               *message_summaries.ACTIONS, "thread.proposal", "thread.file", "thread.review", "thread.post", "thread.reply", "thread.append", "thread.append.v1", "thread.append.status", thread_labels.READ})
WRITES = (frozenset({"tag.add", "tag.remove", "setting.set", "subscription.set", "subscription.remove"})
          | thread_request.WRITES | thread_registry.WRITES | thread_direct.WRITES | {thread_status.UPDATE}
          | {thread_archive.ARCHIVE, thread_review.PLACE, thread_record.APPEND, thread_chat.SPAWN, thread_start.START, thread_answer.PENDING, thread_answer.ANSWER, thread_reconciliation.ACTION,
              *thread_replace.ACTIONS, thread_rolling.ANSWER, thread_home_route.TAKE_BACK,
              "thread.file", "thread.post", "thread.reply", "thread.append", "thread.append.v1"})
RELABELS = frozenset({"thread.rename", "thread.file"})
UNAUTHORIZED = "thread_ledger_unauthorized"
FINISH_FIELDS = ("thread_id", "request_id", "expected_revision", "expected_lead", "reason", "evidence", "ruling_message_id",
                 "operator_source", "final", "members")
# authorize_desk_setting checks the ruling and records the bound desk's change.
DESK_SETTINGS = (tags.STATUS_ENFORCEMENT, tags.CLOSE_CHECK, tags.CLOSE_NOTICE, tags.ROLLING, tags.HOME_DISCUSSIONS)
LOCK_FREE_READS = frozenset("thread_ledger." + action for action in
                            ("tags", "timeline", "audit", "brief", "setting.get", "thread.append.status", "subscription.get",
                             "subscription.list", "rebuild", "rows.list", *thread_registry.READS, *thread_record.READS,
                             thread_start.STATUS, thread_answer.READ, thread_status.READ, thread_points.READ, thread_review.DUE,
                             thread_home_route.READ, thread_labels.READ, *thread_home.READS))
REBUILD_PAGE_SIZE = 200
READINESS_TIMEOUT = 10.0
#: kv key holding the episode of an announced initialize failure until a later boot recovers it.
INIT_EPISODE_KEY = "thread_ledger.init_episode"
log = logging.getLogger(__name__)
SOURCE_READ_ERRORS = (RetentionError, sqlite3.Error, OSError, KeyError, TypeError, ValueError)


def _actor_role(conn, composite, server, auth):
    if auth.get("scoped_principal") or auth.get("dot_principal"):
        raise ValueError(UNAUTHORIZED)
    principal = auth.get("operator_principal") or ""
    if auth.get("operator_authenticated") is True and principal.startswith("operator:"):
        return "operator", principal, None
    stream, generation = auth.get("stream_id"), auth.get("session_generation")
    if auth.get("token_verified") is not True or not stream or not generation:
        raise ValueError(UNAUTHORIZED)
    try:
        _assistant_actor_conn(conn, stream, generation)
    except ValueError as exc:
        raise ValueError(UNAUTHORIZED) from exc
    if composite is not None and composite.enabled:
        binding = composite.owed.binding(conn)
        if (binding.get("stream_id"), binding.get("generation")) == (stream, generation):
            return "desk", stream, generation
    rulings = getattr(server, "lane_rulings", None)
    if rulings is not None:
        advisor = rulings.binding_conn(conn)
        if (advisor.get("state") in {"ready", "same_primary"}
                and (advisor.get("stream_id"), advisor.get("generation")) == (stream, generation)):
            return "advisor", stream, generation
    return "seat", stream, generation


async def _closing_reports(stack, assets, sources, assignments):
    # Publish takes lifecycle then review. Never queue here: submit takes
    # review then host transfer, while ask takes host transfer then lifecycle.
    busy = False
    try:
        async with asyncio.timeout(0):
            await stack.enter_async_context(assets._review_lock)
    except TimeoutError:
        busy = True
    # The lifecycle lock prevents first publication even when an unrelated
    # review owns the lock. A bound report needs a stable review snapshot.
    cards = await assets._call("thread_close_cards", sources=sources, busy=busy, assignments=assignments)
    if cards is None or (cards and not await assets.notify._db.call("thread_cards_consumed", cards)):
        return "thread_review_busy" if busy else "thread_report_pending"


def _require_lead(conn, actor, generation, identity):
    thread_registry.require_enabled(conn)
    if not isinstance(identity, str) or not thread_leads.lead_may_read(conn, actor, generation, identity):
        raise ValueError(UNAUTHORIZED)


def _subject(args, role, actor):
    identity = args.get("subject")
    if not isinstance(identity, str):
        raise ValueError("thread_subject_invalid")
    kind, _, key = identity.partition(":")
    stream = args.get("stream")
    if kind not in tags.SUBJECT_KINDS or not key or (stream is not None and not isinstance(stream, str)):
        raise ValueError("thread_subject_invalid")
    if role == "seat":
        if kind not in {"direct_message", "direct_reply"} or stream not in (None, actor):
            raise ValueError(UNAUTHORIZED)
        stream = actor
    return kind, key, stream


def _find_subject(conn, args, role, actor, *, correcting=False, questions_path=None, memory_root=None):
    kind, key, stream = _subject(args, role, actor)
    if kind in tags.QUESTION_KINDS and stream in (None, ""):
        try:
            with tags.open_questions(questions_path) as db:
                entry = tags.resolve(conn, kind, key, stream, question_db=db)
                if entry and correcting:
                    producer = tags.question_row(db, key)["producer_stream_id"]
                    origin = thread_direct.membership(conn, producer)
                    if origin or thread_direct.reserved_name(producer):
                        if not origin or thread_direct.audience(conn, origin) != actor:
                            raise ValueError("thread_direct_unauthorized")
                        tag = args.get("tag")
                        if (isinstance(tag, str) and tag.startswith("thread:")
                                and thread_direct.audience(conn, tag.removeprefix("thread:")) != actor):
                            raise ValueError("thread_direct_unauthorized")
        except (sqlite3.Error, OSError) as exc:
            raise ValueError("thread_ledger_source_unavailable") from exc
    elif kind == "spec_change" and correcting:
        # The filing transaction has already materialized the subject. Keep
        # corrections on the stored entry under the existing actor/writer lock.
        entry = None
        if stream in (None, ""):
            subject = (kind, "", key)
            row = conn.execute(f"SELECT * FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject).fetchone()
            if row is not None:
                entry = tags.Entry(
                    subject, kind, row["happened_at"], row["author"], row["opening_words"],
                    json.loads(row["pointer_json"]), detail=row["detail"], missing=bool(row["source_missing"]),
                )
    else:
        entry = tags.resolve(conn, kind, key, stream, memory_root=memory_root)
    if entry is not None:
        return entry if correcting else entry.subject
    if not correcting:
        params = (kind, key) if stream is None else (kind, key, stream)
        scope = "" if stream is None else " AND subject_stream=?"
        where = " WHERE subject_kind=? AND subject_id=?" + scope
        stored = conn.execute("SELECT subject_stream FROM v2_thread_tags" + where +
                              " UNION SELECT subject_stream FROM v2_thread_entries" + where +
                              " LIMIT 2", (*params, *params)).fetchall()
        if len(stored) > 1:
            raise ValueError("thread_subject_ambiguous")
        if stored:
            return (kind, stored[0][0], key)
    raise ValueError("thread_subject_not_found")


def progress(conn):
    positions = {row["source"]: row["happened_at"] for row in conn.execute(
        "SELECT source,happened_at FROM v2_thread_filing_state WHERE subject_stream='' AND subject_id=''")}
    paused = False
    sources = (*SOURCES, peer.TELL_CURSOR) if peer.TELL_CURSOR in positions else SOURCES
    reached = {source: positions.get(source) for source in sources}
    reached[SPEC_CHANGES] = spec_change_cursor(conn)[2]
    return reached, paused


def progress_text(reached, paused):
    status = " paused" if paused else ""
    return "\n".join(f"{source} reached {when or 'none'}{status}" for source, when in reached.items())


def _goal_lanes(state):
    return {identity: (record.get("facts") or {}).get("lane_id")
            for identity, record in state.get("goal_observations", {}).items()}


def _target(args, *, brief=False):
    choices = ("goal", "lane") if brief else ("goal", "lane", "stream", "thread")
    selected = [(name, args[name]) for name in choices if args.get(name) is not None]
    if len(selected) != 1 or not isinstance(selected[0][1], str) or not selected[0][1].strip():
        raise ValueError("thread_target_invalid")
    return selected[0]


def _date(value):
    try:
        return tags.timestamp(tags.instant(value))
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("thread_time_invalid") from exc


def _entry_out(row):
    item = dict(row)
    item["pointer"] = json.loads(item.pop("pointer_json"))
    item["source_missing"] = bool(item["source_missing"])
    return item


#: Timeline order; `after_key` is the last returned row's values for these columns.
TIMELINE_KEY = ("happened_at", "subject_id", "subject_kind", "subject_stream")


def _after_key(value):
    if (not isinstance(value, (list, tuple)) or len(value) != len(TIMELINE_KEY)
            or not all(isinstance(part, str) for part in value)):
        raise ValueError("thread_after_key_invalid")
    _date(value[0])
    return tuple(value)


def timeline_key(row):
    return [row[name] for name in TIMELINE_KEY]


def timeline_rows(conn, target, *, limit=50, before=None, after_key=None, kinds=None, goal_lanes=None,
                  actor=None, work=False, home_stream=None, anchor_key=None, subjects=None, own=False,
                  exchanges=False):
    """Newest first. `before` is strictly-earlier by timestamp alone, so it skips
    entries tied with the last one seen; `after_key` continues exactly after a row.
    `exchanges` adds the Home messages that belong to the thread without its lead, for the operator and the desk."""
    kind, identity = target
    if kind == "thread":
        thread_registry.require_enabled(conn)
        if not tags.THREAD_ID.fullmatch(identity):
            raise ValueError("thread_id_invalid")
        if not home_stream:
            thread_home.require_ordinary(conn, identity)
    if type(limit) is not int or not 0 < limit < 2**63:
        raise ValueError("thread_limit_invalid")
    params = []
    where = []
    handed = selected = None
    source = "v2_thread_entries e"
    if kind == "stream":
        where.append("e.subject_stream=?")
        params.append(identity)
    elif kind == "thread" and home_stream and not thread_home.source_belongs(conn, home_stream, identity):
        source = """(SELECT kind AS subject_kind,stream_id AS subject_stream,occurrence_id AS subject_id
            FROM v2_assistant_home_occurrences WHERE stream_id=? AND source_thread_id=?) AS members
            CROSS JOIN v2_thread_entries e USING(subject_kind,subject_stream,subject_id)"""
        params.extend((home_stream, identity))
    elif kind == "thread":
        # A native send can freeze tag writes. Include original routes as
        # membership alongside tags and immutable lifecycle events.
        sources = json.dumps([identity] if home_stream or own else thread_registry.thread_source_ids(conn, identity))
        # CROSS JOIN keeps the small membership set outside the lookup even
        # when ORDER BY/LIMIT would favor a scan of the global time index.
        handed = not home_stream and thread_home_route.handed_over(conn, "SELECT value FROM json_each(?)")
        selected = sources
        if handed and exchanges:
            handed, selected = thread_home_route.EXCHANGES, json.dumps(thread_home_route.exchanges(conn, sources))
        source = """(
            SELECT subject_kind,subject_stream,subject_id FROM v2_thread_tags
                WHERE target_kind='thread' AND target_id IN (SELECT value FROM json_each(?))
                AND retired_at IS NULL AND subject_kind!='thread_event'
            UNION
            SELECT 'thread_event','',CAST(sequence AS TEXT) FROM v2_thread_events
                WHERE thread_id IN (SELECT value FROM json_each(?))
            UNION
            SELECT 'operator_message',stream_id,input_identity FROM v2_assistant_composite_routes
                WHERE stream_id IN (SELECT 'thread:'||value FROM json_each(?))
                AND route_id GLOB 'thread-route-*'
                AND (routing_state='queued' OR json_extract(route_json,'$.admission_mode')='thread_v2')
            """ + (" UNION " + handed if handed else "") + """
            ) AS members CROSS JOIN v2_thread_entries e USING(subject_kind,subject_stream,subject_id)"""
        params.extend((sources,) * 3 + ((selected,) if handed else ()))
    else:
        filter_sql = "(t.target_kind=? AND t.target_id=?)"
        params.extend((kind, identity))
        if kind == "lane":
            if goal_lanes is None:
                goal_lanes = _goal_lanes(tags._state_conn(conn))
            goals = [goal for goal, lane in goal_lanes.items() if lane == identity]
            if goals:
                marks = ",".join("?" for _ in goals)
                filter_sql += f" OR (t.target_kind='goal' AND t.target_id IN ({marks}))"
                params.extend(goals)
        tagged = """EXISTS (SELECT 1 FROM v2_thread_tags t
            WHERE t.subject_kind=e.subject_kind AND t.subject_stream=e.subject_stream AND t.subject_id=e.subject_id
            AND t.retired_at IS NULL AND (""" + filter_sql + "))"
        where.append(tagged)
    # A source reference can itself identify a private producer. Filter
    # before the page limit so neither entries nor continuation keys expose it.
    if thread_direct._initialized(conn):
        where.append(organization.VISIBLE_SOURCE)
        params.append(actor)
    if handed:
        # The thread's lead got the text of these Home messages, or their reader may read Home itself.
        where.append(f"({thread_home.VISIBLE_SUBJECT} OR (e.subject_kind,e.subject_stream,e.subject_id) IN ({handed}))")
        params.append(selected)
    elif not home_stream:
        where.append(thread_home.VISIBLE_SUBJECT)
    if work:
        where.append("""NOT EXISTS (SELECT 1 FROM v2_assistant_composite_routes r
            WHERE e.subject_kind='operator_message' AND r.stream_id=e.subject_stream
            AND r.input_identity=e.subject_id AND r.error_code=?)""")
        params.append(thread_answer.STOP)
        limited = (thread_replace.input_limit(conn, thread_registry.canonical_thread_id(conn, identity))
                   if kind == "thread" else None)
        if limited is not None:
            # Input that waits for the thread's next agent is not shown to either of them.
            where.append("""NOT EXISTS (SELECT 1 FROM v2_assistant_composite_routes r
                WHERE e.subject_kind='operator_message' AND r.stream_id=e.subject_stream
                AND r.input_identity=e.subject_id AND r.rowid>?)""")
            params.append(limited)
    # A reopened thread records its last agent before the next takes over (write_lead_return). That is no change.
    where.append("""NOT (e.subject_kind='thread_event' AND e.detail='lead_set' AND EXISTS (SELECT 1 FROM v2_thread_lead_events
        WHERE sequence=CAST(e.subject_id AS INTEGER) AND previous_stream_id=lead_stream_id
          AND previous_generation=lead_generation))""")
    if subjects is not None:
        where.append("""(e.subject_kind,e.subject_stream,e.subject_id) IN (
            SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]')
            FROM json_each(?))""")
        params.append(json.dumps(subjects))
    if before is not None:
        where.append("e.happened_at<?")
        params.append(_date(before))
    if after_key is not None or anchor_key is not None:
        if after_key is not None and anchor_key is not None:
            raise ValueError("thread_after_key_invalid")
        inclusive = anchor_key is not None
        happened, *subject = _after_key(anchor_key if inclusive else after_key)
        compare = ">=" if inclusive else ">"
        where.append("(e.happened_at<? OR (e.happened_at=? AND "
                     f"(e.subject_id,e.subject_kind,e.subject_stream){compare}(?,?,?)))")
        params.extend((happened, happened, *subject))
    if kinds:
        where.append("e.entry_kind IN (" + ",".join("?" for _ in kinds) + ")")
        params.extend(kinds)
    rows = [_entry_out(row) for row in conn.execute(
        f"SELECT e.* FROM {source} WHERE " + (" AND ".join(where) or "1") +
        " ORDER BY e.happened_at DESC,e.subject_id,e.subject_kind,e.subject_stream LIMIT ?", (*params, limit))]
    # Older materialized lead changes include current and prior generations.
    for row in rows:
        if row["entry_kind"] == "thread_event" and row["detail"] in ("lead_set", "lead_cleared"):
            owner = thread_direct.audience(conn, row["pointer"]["thread_id"])
            if owner is not None and owner != actor:
                row["opening_words"] = "Private thread source"
    return rows


def _timeline_page(read_rows, *args, limit, **filters):
    """Look past the last visible key in the same authorized, filtered read."""
    # Leave invalid limits to the existing validator, including booleans.
    window = limit + 1 if type(limit) is int and 0 < limit < 2**63 - 1 else limit
    rows = read_rows(*args, limit=window, **filters)
    more = len(rows) > limit
    if more:
        rows.pop()
    return rows, more


def _home_history_rows(conn, ledger, stream, owner, identity, auth, *, limit, after_key=None, anchor_key=None):
    if (tags.setting(conn, tags.SHARED_HOME_HISTORY) != "on"
            or not thread_home.earlier_source(conn, stream, owner, identity)):
        raise ValueError("thread_not_found")
    actor = thread_record.operator(ledger, auth)
    rows = timeline_rows(conn, ("thread", identity), actor=actor, home_stream=stream,
                         limit=limit, after_key=after_key, anchor_key=anchor_key)
    if anchor_key is not None and (not rows or timeline_key(rows[0]) != anchor_key):
        raise ValueError("thread_not_found")
    return rows


def _read_full_text(conn, row, direct_reader):
    kind, stream, key = row["subject_kind"], row["subject_stream"], row["subject_id"]
    try:
        if kind == "operator_message":
            entry = tags.resolve(conn, kind, key, stream)
            text = entry.text if entry is not None else None
        elif row["entry_kind"] == "publication" and kind == "publication":
            text = tags.publication_text(conn, stream, key)
        elif direct_reader and kind in {"direct_message", "direct_reply"}:
            text = direct_reader(row)
            if text is None:
                return
        else:
            return
    except SOURCE_READ_ERRORS:
        # A lost archive or one unreadable record must not cost the page.
        text = None
    row["full_text"] = isinstance(text, str)
    row["text"] = text if row["full_text"] else row["opening_words"]


def _with_turns(turns, **reader):
    """Stored rows and the turns of the agents that led the thread, as one page."""
    def read(*args, limit, before=None, after_key=None, kinds=None, subjects=None, **filters):
        stored = timeline_rows(*args, limit=limit, before=before, after_key=after_key, kinds=kinds, subjects=subjects, **filters)
        if not turns or subjects or kinds and "direct_reply" not in kinds:
            return stored
        return thread_turns.merged(stored, turns.rows(
            limit, before=before and _date(before), after_key=after_key and _after_key(after_key), **reader), limit)
    return read


def lead_view(conn, ledger, identity, actor, auth, *, limit, lead=(), full=True, after_key=None, byte_budget=None, **filters):
    """The thread as its lead reads it, page by page. A handoff to a new lead is built from the same rows.

    A Chat text is there completely or not at all: without its proof the whole entry is left out."""
    try:
        reader, turns = thread_public_append.filed_reader(conn, ledger, identity, live_too=True)
    except SOURCE_READ_ERRORS:
        reader = turns = None  # Unverified public origin or audience keeps the compact projection.
    read = _with_turns(turns if full else None, lead=lead)
    size = max(limit, 50) if type(limit) is int and limit > 0 else limit
    rows, more = [], True
    while more and (not rows or len(rows) <= limit):
        page, more = _timeline_page(read, conn, ("thread", identity), limit=size, after_key=after_key, actor=actor,
                                    work=True, **filters)
        after_key = timeline_key(page[-1]) if page else None
        for row in page:
            if row["subject_kind"] in ("direct_message", "direct_reply"):
                proof = dict(row)
                _read_full_text(conn, proof, reader)
                if not proof.get("full_text"):
                    continue
            rows.append(row)
    more, rows = more or len(rows) > limit, rows[:limit]
    enrich_timeline(conn, ledger, rows, identity, "seat", auth, full, reader, byte_budget=byte_budget)
    return rows, more


def _undelivered(conn, ledger, rows, auth):
    """Operator messages for a lead that were refused before input. A refused reader or source has no marks."""
    shown = {(row["subject_stream"], row["subject_id"]) for row in rows
             if row["subject_kind"] == "operator_message" and row["subject_stream"].startswith("thread:")}
    routes = {thread_route_id(key) for _, key in shown}
    if not routes:
        return set()
    try:
        thread_record.operator(ledger, auth)
    except SOURCE_READ_ERRORS:
        return set()
    found, sources = set(), {}
    for sent in conn.execute(f"SELECT * FROM {tags.ROUTE_TABLE} WHERE route_id IN ({','.join('?' * len(routes))})",
                             tuple(routes)):
        stream, subject = sent["stream_id"], (sent["stream_id"], sent["input_identity"])
        if (subject not in shown or not (sent["actor_stream_id"] or "").startswith("operator:")
                or json.loads(sent["route_json"] or "{}").get("admission_mode") != "thread_v1"
                or thread_composite._response(sent)["state"] != "not_delivered"):
            continue
        if stream not in sources:
            try:
                thread_composite._sources(conn, ledger, stream.removeprefix("thread:"))
                sources[stream] = True
            except SOURCE_READ_ERRORS:
                sources[stream] = False
        if sources[stream]:
            found.add(subject)
    return found


def enrich_timeline(conn, ledger, rows, identity, role, auth, full, direct_reader=None, *, byte_budget=None):
    checked = set()
    undelivered = _undelivered(conn, ledger, rows, auth) if full and role == "operator" else ()
    summary_rows = []
    for index, row in enumerate(rows):
        if row["subject_stream"].startswith("thread:"):
            if row["subject_kind"] == "operator_message":
                row["request_id"] = row["subject_id"]
                if (row["subject_stream"], row["subject_id"]) in undelivered:
                    row["delivery"] = "not_delivered"
            elif row["subject_kind"] == "publication":
                ref = conn.execute("""SELECT reply_to_message_id,event_id FROM v2_assistant_composite_publications
                    WHERE stream_id=? AND publication_key=?""", (row["subject_stream"], row["subject_id"])).fetchone()
                if ref and ref[0]:
                    row["request_id"] = ref[0]
                    links = [m[0] for m in conn.execute("""SELECT reply_to_message_id
                        FROM v2_assistant_composite_publications WHERE stream_id=? AND event_id=?
                        ORDER BY reply_to_message_id""", (row["subject_stream"], ref[1]))]
                    if len(links) > 1 and all(thread_record.authorize_subject(
                            conn, ledger, ("operator_message", row["subject_stream"], m), role, auth) for m in links):
                        row["reply_to_message_ids"] = links
            stream = row["subject_stream"]
            if stream not in checked and row.get("request_id") and thread_record.authorize_subject(
                    conn, ledger, ("operator_message", stream, row["request_id"]), role, auth):
                checked.add(stream)
        if full:
            _read_full_text(conn, row, direct_reader)
            if (row.get("full_text") and not row.get("source_missing")
                    and row["subject_kind"] in ("operator_message", "direct_message")):
                if byte_budget is None:
                    summary_rows.append(row)
                else:
                    # A bounded read must count the summary before advancing its cursor.
                    message_summaries.annotate_timeline(conn, ledger.store, [row])
            if row["subject_kind"] == "publication" and row.get("full_text") and not row["source_missing"]:
                # The authorized timeline membership above also owns the saved
                # publication's dashboard link metadata and preview attachment, when it has one.
                publication = conn.execute(f"""SELECT json_extract(p.canonical_payload_json,'$.dashboard_link') AS link,
                    u.blob_sha,u.size_bytes FROM {tags.PUBLICATION_TABLE} p
                    LEFT JOIN v2_attachment_refs r ON r.owner_kind='publication'
                        AND r.owner_id=p.publication_key AND r.stream_id=p.stream_id
                    LEFT JOIN v2_attachment_uploads u ON u.upload_id=r.upload_id AND u.blob_sha=r.blob_sha
                        AND u.state='ready' AND u.media_type='image/png'
                    WHERE p.stream_id=? AND p.publication_key=? AND p.merged_into_event_id IS NULL
                      AND json_extract(p.canonical_payload_json,'$.dashboard_link.dashboard') IS NOT NULL""",
                    (row["subject_stream"], row["subject_id"])).fetchone()
                if publication:
                    row["dashboard_link"] = json.loads(publication["link"])
                    if publication["blob_sha"]:
                        row["attachments"] = [{"key": publication["blob_sha"], "mime": "image/png",
                                               "bytes": publication["size_bytes"]}]
                elif (videos := getattr(ledger.server, "chat_videos", None)) is not None and (
                        films := videos.thread_attachments(conn, row["subject_stream"], row["subject_id"])):
                    row["attachments"] = films
            if (row["subject_kind"] == "operator_message" and row["subject_stream"] in checked
                    and row.get("full_text") and not row.get("source_missing")):
                saved = thread_record.lookup(conn, row["request_id"])
                if saved and saved["stream_id"] == row["subject_stream"]:
                    row.update(thread_record.media(conn, saved, operator_view=role == "operator"))
            elif (row["subject_kind"] == "operator_message" and row.get("full_text") and not row["source_missing"]
                  and (thread_home_route.marked(conn, row["subject_stream"], row["subject_id"])
                       or role in {"operator", "desk"}
                       and thread_home_route.ids_of(conn, row["subject_stream"], row["subject_id"]))):
                sent = conn.execute(f"SELECT * FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?",
                                    (row["subject_stream"], row["subject_id"])).fetchone()
                row.update(thread_record.media(conn, sent, operator_view=role == "operator"))
        if byte_budget is not None:
            # Always return one whole entry so a large message cannot stall the cursor.
            byte_budget -= len(json.dumps(row, ensure_ascii=False).encode())
            if index and byte_budget < 0:
                del rows[index:]
                break
        if row["subject_kind"] != "delivery":
            continue
        for source in row["pointer"].get("sources", ()):
            if source[0] != "request":
                continue
            saved = thread_request.stored_decisions(conn, tuple(source))
            timing = next((item for item in (saved or {}).get("deliveries", ())
                           if item["delivery_id"] == row["subject_id"] and item.get("timing_reason")), None)
            if timing:
                row["timing_fallback"] = {"requested": timing["requested_timing"],
                                          "reason": timing["timing_reason"], "row": timing["rule"]}
    if summary_rows:
        message_summaries.annotate_timeline(conn, ledger.store, summary_rows)


def entry_line(row):
    key = f"{row['subject_kind']}:{row['subject_id']}"
    if row["subject_stream"]:
        key += " " + row["subject_stream"]
    detail = (" " + row["detail"]) if row["detail"] else ""
    missing = " [source missing]" if row["source_missing"] else ""
    prefix = f"{row['happened_at']} {row['entry_kind']}{detail} {row['author']} {key}"
    if "full_text" in row:
        mark = "" if row["full_text"] else " [not read in full]"
        if row.get("unmatched"):
            prefix += " [answer without a certain question]"
        return f"{prefix} {row['text']}{mark}"
    return f"{prefix} {row['opening_words']}{missing}".rstrip()


def rollback_wait(conn):
    """Frozen dispatches and notices close on different durable receipts."""
    dispatches = tags.history_query(conn, f"""SELECT r.dispatch_id FROM {tags.ROUTE_TABLE} r
        WHERE r.dispatch_id IS NOT NULL
        AND instr(json_extract(r.route_json,'$.direct_envelope.publish_command'),' --tag ')>0
        AND {routing.DISPATCH_PENDING}
        ORDER BY r.dispatch_id""").fetchall()
    notices = conn.execute("""SELECT notice_id,body FROM v2_outbound_notices
        WHERE kind='dispatch_no_reply' AND delivered_at IS NULL AND terminal_at IS NULL
        ORDER BY notice_id""")
    tagged_notices = []
    for row in notices:
        _, found, tail = row["body"].rpartition("\nFinal: ")
        if found and " --tag " in tail.partition("\n")[0]:
            tagged_notices.append(row["notice_id"])
    return {"dispatches": [row[0] for row in dispatches], "notices": tagged_notices}


def _audit_category(conn, join, where, args, *, examples=True, extra="", sample_time="e.happened_at"):
    source = "FROM v2_thread_entries e " + join + " WHERE " + where
    counts = {row[0]: row[1] for row in conn.execute(
        "SELECT e.entry_kind,count(*) " + source + " GROUP BY e.entry_kind", args)}
    samples = [dict(row) for row in conn.execute(
        "SELECT e.entry_kind,e.subject_kind,e.subject_stream,e.subject_id" + extra + " " + source
        + f" ORDER BY {sample_time} DESC,e.subject_id,e.subject_kind,e.subject_stream LIMIT 50",
        args)] if examples else []
    return {"total": sum(counts.values()), "by_kind": counts, "examples": samples}


def audit_rows(conn, since):
    boundary, args = (" AND e.happened_at>=?", (_date(since),)) if since is not None else ("", ())
    flag_boundary = " AND t.set_at>=?" if since is not None else ""
    join_tags = """JOIN v2_thread_tags t ON t.subject_kind=e.subject_kind AND
        t.subject_stream=e.subject_stream AND t.subject_id=e.subject_id AND t.retired_at IS NULL"""
    join_replies = """JOIN v2_thread_filing_state f ON f.source='reply'
        AND f.subject_stream=e.subject_stream AND f.subject_id=e.subject_id"""
    known_goals = tuple(_goal_lanes(tags._state_conn(conn)))
    unknown_goal = "t.target_kind='goal'"
    if known_goals:
        unknown_goal += " AND t.target_id NOT IN (" + ",".join("?" for _ in known_goals) + ")"
    unknown_lane = """t.target_kind='lane' AND NOT EXISTS (
        SELECT 1 FROM v2_assistant_composite_lanes l WHERE l.lane_id=t.target_id)"""
    unknown_thread = """t.target_kind='thread' AND NOT EXISTS (
        SELECT 1 FROM v2_threads r WHERE r.thread_id=t.target_id)"""
    data = {
        "none": _audit_category(conn, join_tags, "t.target_kind='none'" + boundary, args, examples=False),
        "missing_place": _audit_category(conn, join_tags,
                                         "t.target_kind='none' AND t.none_reason IS NOT NULL" + flag_boundary,
                                         args, extra=",t.none_reason,t.set_at", sample_time="t.set_at"),
        "never_tagged": _audit_category(conn, "", """e.entry_kind!='thread_event' AND NOT EXISTS (
            SELECT 1 FROM v2_thread_tags t
            WHERE t.subject_kind=e.subject_kind AND t.subject_stream=e.subject_stream
            AND t.subject_id=e.subject_id)""" + boundary, args),
        "no_reply": _audit_category(conn, join_replies,
                                    f"e.entry_kind='direct_message' AND {routing.DIRECT_PENDING} AND f.reply_state='no_reply'" + boundary, args),
        "unknown_target": _audit_category(conn, join_tags,
                                          f"(({unknown_goal}) OR ({unknown_lane}) OR ({unknown_thread}))" + boundary,
                                          (*known_goals, *args), extra=",t.target_kind,t.target_id"),
        "missing_source": _audit_category(conn, "", "e.source_missing=1" + boundary, args),
    }
    return data, rollback_wait(conn)


def _audit_lines(categories, waiting):
    lines = []
    for label, category in categories.items():
        detail = ", ".join(f"{kind} {count}" for kind, count in sorted(category["by_kind"].items()))
        lines.append(f"{label} {category['total']}" + (f" ({detail})" if detail else ""))
        for row in category["examples"]:
            target = f" {row['target_kind']}:{row['target_id']}" if "target_kind" in row else ""
            reason = f" {row['set_at']} — {row['none_reason']}" if row.get("none_reason") else ""
            lines.append(f"  {row['entry_kind']} {row['subject_kind']}:{row['subject_id']} "
                         f"{row['subject_stream']}{target}{reason}".rstrip())
    for kind, identities in waiting.items():
        lines.append(f"open tagged {kind} {len(identities)}")
        lines.extend(f"  {identity}" for identity in identities)
    return lines


def _peer_audit_lines(placement):
    if placement["activation"] is None:
        return ["peer ingress slice 1 waiting for activation"]
    placed, total = placement["placed"], placement["total"]
    share = f" ({placed / total:.1%})" if total else ""
    lines = [f"peer ingress slice 1 placed {placed} of {total}{share}; unfiled {placement['unfiled']}"]
    for reason, count in sorted(placement["by_reason"].items()):
        lines.append(f"  {reason} {count}")
        lines.extend(f"    {kind}:{identity} {stream}"
                     for kind, stream, identity in placement["examples"][reason])
    lines.append("  tell witness: retained source rows; send witness: " + placement["send_coverage"])
    return lines


def _report_audit_lines(reports):
    lines = [f"reports filed {reports['filed']} of {reports['ingested']}, placed {reports['placed']}"]
    lines.extend(f"  report status {status} {count}" for status, count in sorted(reports["by_status"].items()))
    lines.extend(f"  report placement {basis} {count}" for basis, count in sorted(reports["placement_bases"].items()))
    lines.extend(f"  report placement reason {reason} {count}"
                 for reason, count in sorted(reports["placement_reasons"].items()))
    return lines


def _source_coverage_lines(heading, groups):
    lines = [heading]
    for group in sorted(groups, key=lambda item: (item["recipient_stream_id"], item["path"])):
        total = group["total"]
        labels = [group["recipient_stream_id"], group["cohort"], group["path"]]
        labels.extend(group[key] for key in ("carrier_path", "sender_kind", "service_id") if group[key])
        lines.append(f"  {' '.join(labels)} "
                     f"filed {group['filed']}/{total} ({group['filed'] / total:.1%}), "
                     f"placed {group['placed']}/{total} ({group['placed'] / total:.1%})")
        lines.extend(f"    reason {reason} {count}" for reason, count in sorted(group["reasons"].items()))
        lines.extend(f"    placement {basis} {count}" for basis, count in sorted(group["placement_bases"].items()))
    return lines


def _notice_audit_lines(notices):
    lines = _source_coverage_lines("retained notice source coverage", notices["groups"])
    for group in notices["tell_origins"]:
        sender = group["sender_kind"] or "null"
        service = f" {group['service_id']}" if group["service_id"] else ""
        lines.append(f"  tell origins {group['recipient_stream_id']} {group['cohort']} "
                     f"{group['path']} {sender}{service} {group['total']}")
    lines.append(f"  unattributed tell receipts {notices['tell_receipt_unattributed']}")
    for kind, count in sorted(notices["native_gaps"].items()):
        witness = notices["native_witnesses"][kind]
        unavailable = f", unavailable {witness['unavailable']}" if "unavailable" in witness else ""
        no_prompt = f", not requested {witness['not_requested']}" if "not_requested" in witness else ""
        lines.append(f"  retained native gap {kind} {count} ({witness['status']}{unavailable}{no_prompt})")
    return lines


def _delivery_audit_lines(coverage):
    def share(value, total):
        return f"{value}/{total} ({value / total:.1%})" if total else "0/0"

    lines = ["delivery coverage" + (f" since {coverage['since']}" if coverage.get("since") else "")]
    named_gaps = Counter({"operator_tell_source_out_of_scope": 0, "untyped_service_tell_source_out_of_scope": 0,
                          peer.SELF_TELL_SOURCE_GAP: 0})
    if direct := coverage.get("direct_peer_receipts"):
        lines.append(f"  direct peer receipts examined {direct['examined']}, confirmed {direct['confirmed']}, "
                     f"both filed {direct['both_filed']}, missing {direct['missing']}, "
                     f"anchored {direct['anchored']}, receipt only {direct['receipt_only']}")
        for field in ("reasons", "excluded"):
            lines.extend(f"    direct receipt {field} {reason} {count}"
                         for reason, count in sorted(direct[field].items()))
    if replay := coverage.get("direct_tell_backfill"):
        counts = replay.get("counts", {})
        lines.append(f"  direct tell backfill through row {replay['position']}/{replay['ceiling']}, "
                     f"filed {counts.get('filed', 0)}, pending {counts.get('pending', 0)}")
        lines.extend(f"  archived direct tell backfill {kind} {count}"
                     for kind, count in sorted(replay.get("archive_counts", {}).items()))
    for group in coverage["groups"]:
        total = group["total"]
        sender = group.get("sender_kind")
        label = f" sender={sender if sender is not None else 'null'}" if group["tell_receipt"] else ""
        if service := group.get("service_id"):
            label += f" service={service}"
        if kind := group.get("notice_kind"):
            label += f" notice_kind={kind}"
        lines.append(f"  {group['cohort']} {group['recipient_stream_id']} {group['path']} {group['unit']}{label} "
                     f"source {share(group['source_filed'], total)}, delivery {share(group['delivery_filed'], total)}, "
                     f"both {share(group['both_filed'], total)}, placed {share(group['placed'], total)}")
        for reason, count in sorted(group["reasons"].items()):
            if reason in named_gaps:
                named_gaps[reason] += count
            lines.append(f"    reason {reason} {count}")
        for basis, count in sorted(group.get("placement_bases", {}).items()):
            lines.append(f"    placement {basis} {count}")
    for gap, count in sorted(named_gaps.items()):
        lines.append(f"  source gap {gap} {count}")
    send_replay = Counter()
    for replay in coverage.get("direct_send_replay", {}).values():
        send_replay.update(replay["counts"])
    send_replay.update(coverage.get("direct_send_replay_gaps", {}).values())
    for reason, count in sorted(send_replay.items()):
        lines.append(f"  send replay {reason} {count}")
    for kind, count in sorted(coverage["unattributed_by_notice_kind"].items()):
        lines.append(f"  unattributed notice kind {kind} {count}")
    for kind, count in sorted(coverage["pre_fix_unstamped_by_notice_kind"].items()):
        lines.append(f"  pre-fix unstamped notice kind {kind} {count}")
    for kind, count in sorted(coverage.get("pre_fix_ordinary_unstamped_by_notice_kind", {}).items()):
        lines.append(f"  pre-fix unstamped ordinary notice kind {kind} {count}")
    gaps = coverage["native_gaps"]
    startup = gaps.get("native_startup_prompt", {})
    heartbeat = gaps.get("heartbeat_timer_paste", {})
    lines.append(f"  native startup prompt gap {startup.get('retained', 'unavailable')}")
    lines.append(f"  spawn paste gap direct {startup.get('direct_paste', 'unavailable')}, "
                 f"staged {startup.get('staged_paste', 'unavailable')}")
    lines.append(f"  heartbeat paste gap confirmed {heartbeat.get('confirmed', 'unavailable')}, "
                 f"uncertain {heartbeat.get('uncertain', 'unavailable')}")
    for disposition, outcomes in sorted(coverage["decision_outcomes"].items()):
        lines.append(f"  {disposition} " + ", ".join(f"{name} {count}" for name, count in sorted(outcomes.items())))
    return lines


def _rebuild_rows(conn, cutoff, after, *, questions_path=None):
    tags.archived_event_table(conn)
    subjects = conn.execute(f"""SELECT subject_kind,subject_stream,subject_id FROM v2_thread_entries
        WHERE written_at<=? AND (subject_kind,subject_stream,subject_id)>(?,?,?)
        UNION SELECT subject_kind,subject_stream,subject_id FROM v2_thread_tags
        WHERE set_at<=? AND (subject_kind,subject_stream,subject_id)>(?,?,?)
        UNION SELECT 'thread_event','',CAST(sequence AS TEXT) FROM v2_thread_events
        WHERE created_at<=? AND ('thread_event','',CAST(sequence AS TEXT))>(?,?,?)
        {tags.HEARTBEAT_REBUILD_SUBJECTS}
        ORDER BY 1,2,3 LIMIT ?""", ((cutoff, *after) * 5) + (REBUILD_PAGE_SIZE,)).fetchall()
    writes, memory_subjects = [], []
    with ExitStack() as sources:
        question_db = None
        for kind, stream, identity in subjects:
            subject = (kind, stream, identity)
            if delivery.dispatch_shadow(conn, kind, identity, stream):
                continue
            if kind == "spec_change":
                memory_subjects.append(subject)
                continue
            if kind in tags.QUESTION_KINDS and question_db is None:
                question_db = sources.enter_context(tags.open_questions(questions_path))
            entry = tags.resolve(conn, kind, identity, stream, question_db=question_db)
            retained_placement = kind == "tell" or (entry is not None and entry.pointer.get("tell_id"))
            if entry is not None and not retained_placement:
                writes.append(tags.private_entry(entry).values(cutoff))
                continue
            old = conn.execute(
                f"""SELECT subject_kind,subject_stream,subject_id,entry_kind,happened_at,author,
                    opening_words,detail,pointer_json FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}""",
                subject).fetchone()
            if old is not None and (entry is None or "placement" in json.loads(old["pointer_json"])):
                writes.append((*old, int(entry is None), cutoff))
            elif entry is not None:
                writes.append(tags.private_entry(entry).values(cutoff))
            else:
                earliest = conn.execute(
                    f"SELECT set_at FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH} ORDER BY set_at,id LIMIT 1",
                    subject).fetchone()[0]
                writes.append(tags.Entry(subject, kind, earliest, "", "", {}, missing=True).values(cutoff))
    return writes, memory_subjects, [tuple(subject) for subject in subjects]


def _rebuild_spec_changes(root, subjects, cutoff):
    by_sha = {subject[2].rpartition("@")[2]: subject for subject in subjects}
    if len(by_sha) != len(subjects) or any(not tags.COMMIT_SHA.fullmatch(sha) for sha in by_sha):
        raise OSError("invalid retained spec change subject")
    writes = []
    for commit in tags.memory_commits(root, "--no-walk=unsorted", *by_sha):
        result = tags.spec_change_entry(root, commit)
        if result is None or result[0].subject != by_sha.get(commit[0]):
            raise OSError("retained spec change does not match its commit")
        writes.append(result[0].values(cutoff))
    if len(writes) != len(subjects):
        raise OSError("incomplete spec change rebuild page")
    return writes


def _rebuild_reached_page(conn, source, after, through, start, cutoff, stream):
    page = read_page(conn, source, after, through=through, limit=REBUILD_PAGE_SIZE)
    entries = []
    start = source_cutoff(source, start)
    cutoff_time = tags.instant(cutoff)
    project_source = source in source_events.REBUILD_SOURCES
    snapshot = effective_membership_ids_conn(conn) if project_source and page else None
    for row in page:
        if not row["created_at"] or not start <= source_time(source, row) <= cutoff_time:
            continue
        entry = (source_events.rebuild_entry(conn, source, row, snapshot) if project_source
                 else message_entry(conn, source, row, stream))
        if entry is not None:
            entries.append(tags.private_entry(entry).values(cutoff))
    next_position = page[-1]["filing_rowid"] if len(page) == REBUILD_PAGE_SIZE else through
    return entries, next_position


def _tag_line(row):
    setter = row["set_by"] + ("@" + row["set_generation"] if row["set_generation"] else "")
    label = tags.tag_text((row["target_kind"], row["target_id"]))
    line = f"{label} {row['origin']} set by {setter} at {row['set_at']}"
    if row.get("none_reason"):
        line += f" — {row['none_reason']}"
    if row["retired_at"] is not None:
        retirer = row["retired_by"] + ("@" + row["retired_generation"] if row["retired_generation"] else "")
        line += f" retired by {retirer} at {row['retired_at']}"
    return line


def _thread_destinations(conn, subject):
    return tuple(identity for kind, identity in tags.live_tags(conn, subject) if kind == "thread")


def _filing_links(conn, stream, messages):
    """The two sources of Home links, for just the inputs in this write."""
    links = {}
    for message in messages:
        threads = _thread_destinations(conn, ("operator_message", stream, message))
        if threads:
            links[message, "tags"] = threads
        row = conn.execute("""SELECT event_id, thread_ids_json FROM v2_assistant_thread_links
            WHERE stream_id=? AND message_id=?""", (stream, message)).fetchone()
        if row and row[1] != "[]":
            links[message, "about"] = tuple(row)
    return links


def _changed_origins(conn, stream, before, messages):
    """Compare links under the writer lock, including a replay or a tag-only correction."""
    if before is None:
        return None
    after = _filing_links(conn, stream, messages)
    from assistant_thread_origins import affected_sequences
    removed = {message for (message, kind), value in before.items() if after.get((message, kind)) != value}
    return affected_sequences(conn, stream, removed)


def _list_marker(conn, action, identity):
    """BEGIN IMMEDIATE excludes other writers. Retries and no-ops add no registry event."""
    if action in {"thread.open", "thread.park", "thread.reopen", "thread.lead.clear", "thread.finish"}:
        return conn.execute("SELECT MAX(sequence) FROM v2_thread_events").fetchone()[0]
    if action not in RELABELS:
        return None
    if not isinstance(identity, str):
        return None  # The operation itself refuses it.
    title = conn.execute("""SELECT title FROM v2_thread_events WHERE thread_id=? AND title IS NOT NULL
        ORDER BY sequence DESC LIMIT 1""", (identity,)).fetchone()
    return title and title[0], organization.filing(conn, identity)["home_lane"]


class ThreadLedger:
    def _open_with_lead(self, conn, opened, args, actor, generation):
        """A thread that the desk opens, or opens again, gets its lead and lane in the same transaction."""
        lead, again = args.get("lead"), "thread_id" in args
        if lead is None:
            if args.get("home_lane") is not None or again and "home_lane" in args or thread_home_route.one_way(conn):
                asked = shlex.quote(str(args.get("ruling_message_id") or "MESSAGE_ID"))
                raise ValueError("thread_reopen_lead_required: nobody would work there. Start an agent with agent-orch "
                                 f"spawn --thread {args['thread_id']} --home-message-id={asked} and its role and "
                                 "objective. Name the thread in the brief and tell the agent to wait silently for the "
                                 "reopening and end its first turn with exactly this line: Nothing new. Then repeat "
                                 "this command with --lead and the agent's stream" if again else
                                 "thread_open_lead_required: hand the message over with places, which opens the thread "
                                 "with its lead, or open it with --lead and --home-lane")
            return opened
        identity, filed = opened["thread_id"], organization.filing(conn, opened["thread_id"])
        # A thread that comes back stays in its lane unless the desk names another one or none.
        lane = filed["home_lane"] if again and "home_lane" not in args else None
        declined = "home_lane" in args and args["home_lane"] is None
        if not lane and not declined:
            lane = organization.opening_lane(conn, self.composite_stream, args.get("home_lane"))
        bound = thread_registry.request(conn, self.composite_stream, "thread.lead.set", dict(thread_id=identity, stream=lead),
                                        actor, generation, front_desk=front_desk_spec(self.composite))
        thread_chat.register_lead(conn, dict(bound, stream_id=self.composite_stream), reopened=again)
        if lane != filed["home_lane"]:
            organization.file_home_lane(conn, self, dict(thread_id=identity, filing_mode="home_lane_v1",
                                                         expected_filing=filed["sequence"], home_lane=lane),
                                        actor, generation, role="desk")
        return thread_registry.request(conn, self.composite_stream, "thread.show", dict(thread_id=identity), actor, generation)

    def __init__(self, store=None, composite=None, server=None, *, shadow=None):
        self._store, self._composite, self.server = store, composite, server
        self._local_parent = None
        self.questions_path = None
        self.shadow = shadow
        #: ThreadLedgerFiling, which sets itself here.
        self.filing = None
        self.memory_root, _ = _resolve_specs_memory_root()
        self._ready = asyncio.Event()
        #: Phone push for a finished thread. Only the primary assistant's ledger gets one.
        self.finish_push = None
        self.direct_lock = asyncio.Lock()
        self._public_fence_recovery_task = None
        self.archive_lock = asyncio.Lock()
        self.archive_closes = {}
        self.available = False
        self.duty_holders = {}
        self.summary_frontier = None
        self.home_setup_pending = False
        self.thread_home = False
        self.protected_home = False
        self.shared_home_history = False
        self.home_direct_reply = False
        self.init_error = None
        self.subscriber_timing = False
        self.start_required = False

    @property
    def store(self):
        return self._store if self._store is not None else getattr(self.server, "store", None)

    @property
    def composite(self):
        return self._composite if self._composite is not None else getattr(self.server, "assistant_composite", None)

    @property
    def composite_stream(self):
        composite = self.composite
        if composite is not None:
            return composite.config.stream_id or self._local_parent
        return None

    def _standalone_parent(self, conn):
        # This is only a ledger namespace. Never provision an assistant or
        # infer authority from the presence of an earlier installation's rows.
        composite = self.composite
        host = getattr(self.server, "local_host", None)
        if (composite is None or composite.config.stream_id or composite.enabled
                or not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", host)):
            return None
        parent = host + ":assistant"
        if conn.execute("SELECT 1 FROM v2_threads WHERE stream_id<>? LIMIT 1", (parent,)).fetchone():
            log.warning("subsystem=thread_ledger bug_ref=threads_on_install action=local_parent_conflict")
            return None
        return parent

    async def write(self, fn, *, settle_on_cancel=False):
        from thread_promise_notices import writer
        async with writer(self.store):
            return await self.store.submit(fn, settle_on_cancel=settle_on_cancel)

    async def proven_turn_ended(self, stream_id, generation, observed_start, observed_end):
        await thread_status_reminders.turn_ended(self, stream_id, generation, observed_start, observed_end)
        await message_summaries.turn_ended(self, stream_id, generation)

    def wake_duties(self):
        """The duty pass sends a classified message to its thread and brings the lead's filed answer back."""
        if (rulings := getattr(self.server, "lane_rulings", None)) is not None:
            rulings.wake()

    async def publish_duties(self):
        publish = getattr(self.composite, "publish_duties", None)
        if publish is not None:
            await publish()

    async def verify_home_history_operator(self, auth):
        await asyncio.to_thread(thread_record.operator, self, auth)

    def assistant_thread_origins_authorized(self, stream, auth):
        from assistant_thread_origins import _authorized

        return _authorized(self, stream, auth)

    async def live_publication(self, event, auth):
        """One stored occurrence on the feature reader. Never run a history sweep on a send."""
        from assistant_thread_origins import _annotate, _authorized

        stream = event["stream_id"]
        if not _authorized(self, stream, auth):
            return None
        try:
            # A reply may inherit its destination or quote an archived input.
            # Only the archive-aware reader can prove the parent is unique.
            # Keep the same single-occurrence budget, even behind a slow page.
            annotated, = await self.store.read_feature(
                lambda conn: _annotate(conn, stream, [event]),
                slow=bool(event.get("reply_to_message_id")), deadline_s=0.25)
        except (TimeoutError, OSError, ValueError, sqlite3.Error, RetentionError):
            return None
        return annotated if _authorized(self, stream, auth) else None

    async def read_assistant_thread_origins(self, stream, page, auth):
        from assistant_thread_origins import strip_origins, _authorized, _annotate

        def origin(event):
            raw = event.get("raw")
            return raw.get("thread_origin") if isinstance(raw, dict) else None

        page = strip_origins(page)
        if not _authorized(self, stream, auth):
            return page
        try:
            result = await self.store.read_feature(lambda conn: _annotate(conn, stream, page), slow=True, deadline_s=1.0)
            if not _authorized(self, stream, auth):
                return page
            # Confirm only occurrences with optional metadata. A scope or link
            # change during paging withdraws the decoration for that occurrence.
            candidates = [event for event in result if origin(event)]
            if not candidates:
                return page
            fresh = await self.store.read_feature(lambda conn: _annotate(conn, stream, strip_origins(candidates)),
                                                  slow=True, deadline_s=1.0)
            confirmed = {(event["message_id"], event["daemon_seq"]): event for event in fresh}
            for index, event in enumerate(result):
                previous = origin(event)
                if not previous:
                    continue
                current = confirmed.get((event["message_id"], event["daemon_seq"]), page[index])
                checked = origin(current)
                # A changed quote or filing must not take an independently
                # proved name with it. Deliver only the new display facts.
                same_post = (checked and previous["direction"] == checked["direction"] == "from"
                             and previous["thread_id"] == checked["thread_id"] and "title" in checked)
                result[index] = current if same_post or previous == checked else page[index]
        except (TimeoutError, OSError, sqlite3.Error, RetentionError):
            # Missing proof is not a successful withdrawal. Keep ordinary
            # history usable for older clients and signal the gap separately.
            return None
        except ValueError:
            return page
        return result if _authorized(self, stream, auth) else page

    async def handoff_blocked(self):
        """A failed boot cannot verify thread leads, even if old tables survived."""
        return self.init_error is not None

    async def retry_archive_closes(self, stream_id=None):
        await thread_archive.sweep(self, stream_id)

    async def close_blocked(self, target):
        return await self.write(lambda conn: thread_public_append.close_blocked(conn, target))

    def schedule_public_fence_recovery(self):
        """Retry nonblocking witness checks while abandoned fences remain."""
        if self._public_fence_recovery_task is not None and not self._public_fence_recovery_task.done():
            return

        async def recover():
            while True:
                try:
                    if not await thread_public_append.recover_send_fences(self):
                        return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("subsystem=thread_ledger action=public_fence_recovery_failed")
                await asyncio.sleep(1)

        self._public_fence_recovery_task = asyncio.create_task(recover())

    async def record_assistant_classification(
        self, *, stream_id: str, dispatch_id: str, request_id: str, inputs: dict,
        actor_stream_id: str, actor_generation: str, defer_tag_filing=False, desk_binding=None,
    ) -> dict[str, Any]:
        def _op(conn: sqlite3.Connection) -> tuple[dict[str, Any], list[int] | None]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                thread_status_enforcement.require_desk(conn, self, inputs, actor_stream_id, actor_generation)
                # Even a first classification may replace a manual tag or a prior Home mark.
                before = None if defer_tag_filing else _filing_links(conn, stream_id, inputs)

                def file_tags(decisions):
                    with thread_lead_delivery.first_tags(conn, stream_id, classified=True, store=self.store):
                        tags.file_classification(conn, stream_id, decisions, actor_stream_id, actor_generation, ledger=self)

                result = _classify_conn(
                    conn, stream_id=stream_id, dispatch_id=dispatch_id, request_id=request_id,
                    inputs=inputs, actor_stream_id=actor_stream_id, actor_generation=actor_generation,
                    unavailable=defer_tag_filing, file_tags=file_tags, ledger=self)
                result.update(_filing_status_conn(conn, stream_id, unavailable=defer_tag_filing,
                                                  desk_binding=desk_binding))
                # Compare under the writer lock. An added second destination can
                # withdraw the unique parent of an already displayed answer.
                removed = _changed_origins(conn, stream_id, before, inputs)
                conn.commit()
                return result, removed
            except BaseException:
                conn.rollback()
                raise
        result, removed = await self.write(_op)
        if result.get("status") in {"committed", "replayed"}:
            await self._notify_origins(removed)
        return result

    async def correct_assistant_classification(
        self, *, stream_id: str, dispatch_id: str, request_id: str, corrections: dict, expected_revision: int,
        actor_stream_id: str, actor_generation: str,
    ) -> dict[str, Any]:
        def _op(conn: sqlite3.Connection):
            conn.execute("BEGIN IMMEDIATE")
            try:
                thread_status_enforcement.require_desk(conn, self, corrections, actor_stream_id, actor_generation)
                before = _filing_links(conn, stream_id, corrections)
                result = _correct_classification_conn(
                    conn, stream_id=stream_id, dispatch_id=dispatch_id, request_id=request_id,
                    corrections=corrections, expected_revision=expected_revision, actor_stream_id=actor_stream_id,
                    actor_generation=actor_generation, now=_routing_iso_now(), ledger=self)
                result.update(_filing_status_conn(conn, stream_id))
                removed = _changed_origins(conn, stream_id, before, corrections)
                conn.commit()
                return result, removed
            except BaseException:
                conn.rollback()
                raise
        result, removed = await self.write(_op)
        if result.get("status") == "corrected":
            await self._notify_origins(removed)
        return result

    async def correct_assistant_about(self, *, stream_id, request_id, inputs, expected_revision, actor, generation):
        def _op(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                from assistant_thread_origins import _publication, home_event
                message = next(iter(inputs), "")
                post = isinstance(message, str) and message.startswith("publication:")
                if post:
                    # An explicit link can replace an inherited one without
                    # changing the publication's actual destination.
                    seq = home_event(conn, stream_id, message)
                    before = seq and _publication(conn, stream_id, message, seq)
                else:
                    before = _filing_links(conn, stream_id, inputs)
                result = correct_about(conn, self, stream_id, request_id, inputs, expected_revision, actor, generation)
                if post:
                    after = _publication(conn, stream_id, message, result["daemon_seq"])
                    removed = [seq] if before and before != after else []
                else:
                    removed = _changed_origins(conn, stream_id, before, inputs)
                return result, removed

        result, removed = await self.write(_op)
        await self._notify_origins(removed)
        return result

    async def read_assistant_about(self, *, stream_id, message_id, actor, generation):
        def load(conn):
            return about_readback(conn, self, stream_id, message_id, actor, generation)

        try:
            return await self.store.read_feature(load, slow=True)
        except (FeatureReadTimeout, RetentionError, sqlite3.Error, OSError) as exc:
            raise ValueError("assistant_about_source_unavailable") from exc

    async def reconcile_deferred_tag_filing(self, *, stream_id: str) -> dict[str, Any]:
        """Replay tag intents captured during a ledger outage, once the ledger is
        back. Called after a successful ledger initialization."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                with thread_lead_delivery.first_tags(conn, stream_id):
                    result = _reconcile_deferred_tag_filing_conn(conn, stream_id, ledger=self)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
        return await self.write(_op)

    async def initialize(self):
        hooks = getattr(getattr(self.server, "comms", None), "hooks", None)
        if hooks is not None:
            delivery_hook = thread_public_append.ThreadLedgerPublicDelivery(self)
            hooks.public_delivery = delivery_hook

        def prepare(conn):
            return thread_public_append.prepare_receiver(conn)

        def initialize_tables(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                tags.initialize(conn)
                thread_registry.initialize(conn)
                self._local_parent = self._standalone_parent(conn)
                thread_direct.initialize(conn)
                thread_record.initialize(conn)
                thread_answer.initialize(conn)
                thread_reconciliation.initialize(conn)
                thread_chat.initialize(conn)
                thread_turns.initialize(conn)
                thread_replace.initialize(conn)
                thread_public_append.initialize(conn)
                organization.initialize(conn)
                thread_archive.initialize(conn)
                thread_status.initialize(conn)
                thread_status_enforcement.initialize(conn)
                thread_points.initialize(conn)
                thread_review.initialize(conn)
                initialize_about_links(conn)
                thread_subscription.initialize(conn, lead_delivery=True)
                thread_lead_delivery.initialize(conn)
                thread_reply_duty.initialize(conn)
                thread_home_route.initialize(conn)
                thread_request.initialize(conn)
                message_summaries.initialize(conn)
                self.summary_frontier = message_summaries.frontier(conn)
                # Item reminders resolve from these rows whether or not the shadow runs.
                thread_subscription.add_defaults(conn, resolver.defaults(),
                                                 upgrade_desk_immediate=resolver.UPGRADED_DESK_IMMEDIATE)
                delivery.initialize(conn)
                start_threads.initialize(conn)
                initialize_notice_cursor(conn)
                thread_review_events.initialize(conn)
                # Fresh stores get their started and direct_input_started rows.
                tags.ensure_filing_started(conn)
                thread_status_enforcement.start_default(conn)
                thread_review_events.restore_setting(conn, self)
                suffix = tags.tag_argument(conn)
                certified = thread_public_append.receiver_ready(conn)
                initial = home_setup.reserve(conn, self)
            self.home_setup_pending = initial
            self.store.no_reply_final_suffix = suffix
            self.store.summary_rule = message_summaries.rule(conn, self.composite_stream)
            self.thread_home = tags.setting(conn, tags.LEGACY_CUTOFF) == "on"
            self.protected_home = tags.setting(conn, tags.PROTECTED_HOME) != "off"
            self.shared_home_history = tags.setting(conn, tags.SHARED_HOME_HISTORY) == "on"
            self.subscriber_timing = True
            self.start_required = tags.setting(conn, tags.START_REQUIRE) == "on"
            return certified
        try:
            if hooks is not None:
                prepared = await self.write(prepare)
                if hooks.public_delivery is delivery_hook and prepared is True:
                    delivery_hook.ready = True
            certified = await self.write(initialize_tables)
            if hooks is not None and hooks.public_delivery is delivery_hook and certified is True:
                delivery_hook.ready = True
            if self.server is not None:
                if await thread_public_append.recover_send_fences(self):
                    self.schedule_public_fence_recovery()
            if self.shadow is not None:
                await self.shadow.start(self)
            # Do not admit newer ledger corrections until pending projections commit.
            if self.composite_stream is not None:
                await self.reconcile_deferred_tag_filing(stream_id=self.composite_stream)
            self.available = True
        except Exception as exc:
            self.init_error = f"{type(exc).__name__}: {exc}"
            self.start_required = False
            log.exception("subsystem=thread_ledger action=initialize_failed")
        finally:
            self._ready.set()

    async def announce_initialize(self, alerts, *, boot_id):
        """Alert this boot's initialize outcome once the error-alert sink is attached.

        A failure records one `thread_ledger_initialize_failed` fact and keeps its
        episode in kv; later failed boots keep that open episode, and the next boot
        whose initialize succeeds closes it as `recovered` and clears the key. A
        clean boot with no key is silent.
        """
        from error_adapters import ErrorFact

        def key_op(value):
            def op(conn):
                with conn:
                    if value is None:
                        conn.execute("DELETE FROM kv WHERE k=?", (INIT_EPISODE_KEY,))
                    else:
                        conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (INIT_EPISODE_KEY, value))
            return op

        def saved_episode(conn):
            row = conn.execute("SELECT v FROM kv WHERE k=?", (INIT_EPISODE_KEY,)).fetchone()
            return row and row[0]

        if getattr(alerts, "sink", None) is None:
            log.warning("subsystem=thread_ledger action=init_announce_skipped reason=sink_unavailable")
            return
        if not self.available:
            try:
                open_episode = await self.write(saved_episode)
            except Exception:
                open_episode = None
                log.exception("subsystem=thread_ledger action=init_episode_read_failed")
            if open_episode:
                # Consecutive failed boots are one incident; the next good boot recovers it.
                log.warning("subsystem=thread_ledger action=init_episode_still_open")
                return
            episode = "thread_ledger_init:" + boot_id
            fact = ErrorFact("daemon_feature", "thread_ledger_initialize_failed", episode)
            if await alerts.error(fact) is None:
                return
            try:
                await self.write(key_op(episode))
            except Exception:
                log.exception("subsystem=thread_ledger action=init_episode_save_failed")
            return
        episode = await self.write(saved_episode)
        if not episode:
            return
        fact = ErrorFact("daemon_feature", "thread_ledger_initialize_failed", episode, condition="recovered")
        if await alerts.error(fact) is None:
            log.warning("subsystem=thread_ledger action=init_episode_stale")
        await self.write(key_op(None))

    async def wait_ready(self):
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=READINESS_TIMEOUT)
        except TimeoutError as exc:
            raise ValueError("thread_ledger_unavailable") from exc
        return self.available

    def wire_handlers(self):
        handlers = {"thread_ledger." + action: self.handle for action in ACTIONS}
        for action in ("thread.list", "thread.show", thread_chat.SPAWN, thread_start.START, thread_start.STATUS, thread_record.APPEND, thread_archive.ARCHIVE, *thread_record.READS,
                       *thread_home.READS, thread_status.READ, thread_points.READ, thread_rolling.ANSWER):
            handlers["thread_ledger." + action] = self._handle_operator_record
        handlers["thread_ledger." + thread_labels.READ] = self._handle_labels
        handlers["thread_ledger.timeline"] = self._handle_milestone_timeline
        handlers[home_setup.VERB] = self._handle_home_enroll
        return handlers

    async def enroll_fresh_home(self, auth):
        return await home_setup.enroll(self, auth, automatic=True)

    async def _handle_home_enroll(self, msg, *, admit_operator=None):
        if not await self.wait_ready():
            raise VerbError("thread_ledger_unavailable", "Thread storage is unavailable.")
        auth = dict(msg.get("_auth_context") or {}, current_operator=admit_operator() if admit_operator else None)
        try:
            status = await home_setup.enroll(self, auth, expected=msg.get("expected_binding"))
        except ValueError as exc:
            raise VerbError(str(exc), str(exc)) from None
        if status == "enabled":
            # Capabilities are projected at delivery and do not affect the
            # inventory emitter's raw row signature. Refresh existing app sockets.
            await self.server.broadcast({"type": "session.inventory", "sessions": self.server.sessions.list_open()})
        return {"type": home_setup.VERB + ".ok", "status": status}

    _handle_home_enroll.takes_operator_admission = True

    async def _handle_milestone_timeline(self, msg, *, admit_operator=None):
        # Supplementary facts use the original socket without changing the
        # history read's existing authorization.
        auth = dict(msg.get("_auth_context") or {})
        auth["milestone_operator"] = admit_operator() if admit_operator and (
            msg.get("include_milestones") is True or "anchor_key" in msg) else None
        if "anchor_key" in msg:
            auth["current_operator"] = auth["milestone_operator"]
        return await self.handle(dict(msg, _auth_context=auth))

    _handle_milestone_timeline.takes_operator_admission = True

    async def _handle_operator_record(self, msg, *, admit_operator=None):
        # Pin the server's connection-bound proof across queueing and transaction entry.
        auth = dict(msg.get("_auth_context") or {})
        auth["current_operator"] = admit_operator() if admit_operator else None
        return await self.handle(dict(msg, _auth_context=auth))

    _handle_operator_record.takes_operator_admission = True

    async def _handle_labels(self, msg, *, admit_operator=None):
        auth = dict(msg.get("_auth_context") or {}, current_operator=admit_operator() if admit_operator else None)
        return thread_labels.frames(self, await self.handle(dict(msg, _auth_context=auth)), msg, auth)

    _handle_labels.takes_operator_admission = True

    async def handle(self, msg):
        action = msg["type"].removeprefix("thread_ledger.")
        try:
            result = await self.request(action, msg, msg.get("_auth_context") or {})
        except thread_status.StaleCompletion as exc:
            raise VerbError(str(exc), exc.WORDS, latest_source=exc.latest_source) from exc
        except ValueError as exc:
            code = str(exc).split(":", 1)[0]
            if action == thread_rolling.ANSWER:
                reason = "Thread changed. Refresh before deciding." if code == thread_rolling.STALE else str(exc)
                raise VerbError(code, reason, thread_id=msg.get("thread_id")) from exc
            if action == thread_archive.ARCHIVE:
                raise VerbError(code, thread_archive.words(code), thread_id=msg.get("thread_id")) from exc
            raise VerbError(code, str(exc)) from exc
        if (action == "rebuild"
                or action == "setting.set" and msg.get("name") in {tags.PROTECTED_HOME, tags.ROLLING}):
            await self._notify_origins()
        return {"type": msg["type"] + ".ok", **result}

    async def _notify_origins(self, rows=None, *, thread_id=None, list_only=False):
        """Empty scope preserves display. Unknown scope still fails closed."""
        notify = getattr(self.composite, "notify_thread_origins_changed", None)
        if notify is not None:
            await notify(refresh_only=rows == [], affected_seqs=rows, affected_thread_id=thread_id,
                         **({"list_only": True} if list_only else {}))

    def advertise_reply(self, conn, item, auth, protocol):
        """Where an operator's reply to this thread can go now. Every send checks it again."""
        thread_chat.advertise(conn, item)
        if item.get("chat"):
            try:
                thread_start._operator(self, auth)
            except ValueError:
                pass
            else:
                thread_chat.advertise_resume(conn, item)
        if not self.composite or not self.composite.enabled:
            return
        item["append_protocol"] = "composite_v1"
        item["append_target"] = thread_public_append.append_target(conn, self, item, auth)
        if protocol == thread_record.PROTOCOL:
            thread_record.advertise(conn, self, item, auth)
            if item.get("pending_protocol"):
                thread_replace.advertise(conn, item, _actor_role(conn, self.composite, self.server, auth)[1])

    async def read_brief_facts(self, target, auth, now):
        from thread_brief import read_sections

        def load(conn):
            role, actor, generation = _actor_role(conn, self.composite, self.server, auth)
            if role == "seat":
                # A handler receives only their own filed check-ins. Do not
                # grant the desk's lane history, questions or other work.
                from thread_brief import handler_brief
                return handler_brief(conn, self.composite, target, actor, generation)
            self._authorize(conn, "brief", auth)
            if target[0] == "thread":
                thread_home.require_ordinary(conn, target[1])
            return read_sections(conn, self.composite, target, now)

        return await self.store.read_feature(load)

    def _authorize(self, conn, action, auth):
        role, actor, generation = _actor_role(conn, self.composite, self.server, auth)
        if (role == "operator" and not auth.get("operator_authority_source")
                and (action in WRITES or "credential_id" in auth)):
            thread_record.operator(self, auth)
        if action in thread_subscription.ACTIONS and role not in {"operator", "desk"}:
            raise ValueError(UNAUTHORIZED)
        if action in thread_request.ACTIONS or action in thread_status.ACTIONS:
            return role, actor, generation
        if (role == "advisor" and (action in WRITES or action == "rebuild")
                or role == "seat" and action not in {"tags", "timeline", "tag.add", "tag.remove", "thread.show"}):
            raise ValueError(UNAUTHORIZED)
        return role, actor, generation

    async def _show_live(self, stored):
        """The registered Chat uses ordinary live and replay events. Open pages read a thread's own record again by themselves."""
        if not stored["stream_id"].startswith("thread:"):
            event, = await self.store.project_session_events([stored["event"]])
            await self.server.broadcast({"type": "chat.event", "event": event})

    async def _finish(self, args, auth):
        """The desk or the operator finishes a thread, or its lead does when the operator told it to close both."""
        identity, own = args.get("thread_id"), "operator_source" in args
        if not isinstance(identity, str):
            raise ValueError("thread_id_invalid")
        if own and not all(isinstance(args.get(name), str) and args[name].strip() for name in ("operator_source", "final")):
            raise ValueError("thread_finish_final_required")
        members = args.get("members") or []
        if not isinstance(members, list) or not all(
                isinstance(item, (list, tuple)) and len(item) == 3 and all(isinstance(part, str) for part in item) for item in members):
            raise ValueError("thread_finish_members_invalid")
        intent = {name: args[name] for name in FINISH_FIELDS if name in args}
        said = []

        def authorize(conn):
            thread_registry.require_enabled(conn)
            role, actor, generation = _actor_role(conn, self.composite, self.server, auth)
            if not own:
                if role == "seat" and thread_leads.current_lead(conn, identity) == {"stream_id": actor, "generation": generation}:
                    raise ValueError(f"{UNAUTHORIZED}: {thread_registry.lifecycle.lead_words(identity)}")
                return self._authorize(conn, "thread.finish", auth)
            if role == "operator":
                raise ValueError(UNAUTHORIZED)
            return "lead", actor, generation

        def words(conn, intent, new):
            """In the finish, once it is known whether the instruction is new. Only a new one is judged."""
            _, actor, generation = authorize(conn)
            writer = {"stream_id": actor, "generation": generation}
            if new:
                if thread_leads.current_lead(conn, identity) != writer or not thread_leads.may_act(conn, actor, generation):
                    raise ValueError(UNAUTHORIZED)
                organization.require_told_here(conn, self, args["operator_source"], actor, identity)
                if thread_registry.revision(conn, identity, self.questions_path) != intent["expected_revision"]:
                    raise ValueError("thread_revision_conflict")
            # Before anything can wait: a finish that has to wait keeps the words too, so that the agent can leave.
            intent["final"], published = thread_answer.last_words(
                conn, self, identity, writer, f"thread-final:{identity}:{intent['request_id']}", args["final"], members)
            if published:
                said.append(published)
                # The answer itself belongs to the thread. Only what comes after it is a change.
                intent["expected_revision"] = thread_registry.revision(conn, identity, self.questions_path)

        def revision(conn):
            """What this very request was given on, or the state now."""
            prior = conn.execute("""SELECT request_json FROM v2_thread_lifecycle_events WHERE request_id=:key UNION ALL
                SELECT intent_json FROM v2_thread_finish_decisions WHERE request_id=:key AND thread_id=:thread""",
                dict(key=intent.get("request_id"), thread=identity)).fetchone()
            return json.loads(prior[0])["expected_revision"] if prior else thread_registry.revision(conn, identity, self.questions_path)

        await self.store.read_feature(authorize)
        if intent.get("expected_revision") is None:
            if self.filing is not None:
                await self.filing.tick()  # The finish files first, which would change the revision read here.
            intent["expected_revision"] = await self.store.read_feature(revision)
        intent["reason"] = intent.get("reason") or "Finished"
        if intent.get("request_id") is None:
            intent["request_id"] = await self.store.read_feature(lambda conn: thread_registry.lifecycle.unnamed(conn, intent))
        try:
            result = await thread_registry.lifecycle.close(self, intent, auth, authorize=authorize,
                                                           words=words if own else None)
        except (FeatureReadTimeout, RetentionError, sqlite3.Error, OSError) as exc:
            raise ValueError("thread_ledger_source_unavailable") from exc
        for stored in said:
            # Also when the finish has to wait. The main chat does not get these words.
            await self._show_live(stored)
            await self.composite.refresh_activity()
        if "wait_code" in result:
            result["text"] = thread_registry.lifecycle.wait_words(result["wait_code"], result["retry_at"])
        else:
            result["agent"] = await thread_archive.settle(self, intent["request_id"].removeprefix(thread_archive.PREFIX))
        return result

    async def request(self, action, args, auth):
        if action not in ACTIONS:
            raise ValueError("thread_action_invalid")
        if self.store is None:
            raise ValueError("internal_error: thread ledger store unavailable")
        if not await self.wait_ready():
            raise ValueError("thread_ledger_unavailable")
        if args.get("thread_id") == "mine" and action in ("thread.show", "thread.post"):
            # The initial Chat paste can precede registration. Resolve only
            # the caller's own current assignment, then authorize as usual.
            writer = thread_lead_publish.writer(auth)
            def mine(conn):
                identity = thread_leads.lead_thread_of(conn, writer["stream_id"])
                _require_lead(conn, writer["stream_id"], writer["generation"], identity)
                return identity
            args = dict(args, thread_id=await self.store.read_feature(mine))
        if action == thread_rolling.ANSWER or (action == thread_review.PLACE and (
                "review" in args or "show_first_message_id" in args)):
            return await thread_rolling.request(self, action, args, auth)
        if action == thread_labels.READ:
            return await thread_labels.read(self, args, auth)
        if action in thread_direct.ACTIONS:
            return await thread_direct.request(self, action, args, auth)
        if action == thread_chat.SPAWN:
            return await thread_chat.spawn(self, args, auth)
        if (action in (thread_start.START, thread_record.APPEND, "thread.append.v1")
                and (not self.composite or not self.composite.enabled)):
            # These protocols persist assistant work. A standalone Chat
            # has a native send path and must never leave work for a later desk.
            raise ValueError("thread_composite_unavailable")
        if action == thread_archive.ARCHIVE:
            return await thread_archive.request(self, args, auth)
        if action == "thread.finish" and not await self.store.read_feature(
                lambda conn: thread_direct.audience(conn, args.get("thread_id")) is not None):
            return await self._finish(args, auth)  # A private thread has no desk. It keeps its own checks below.
        if action in thread_replace.ACTIONS:
            return await thread_replace.request(self, action, args, auth)
        if action == thread_start.START:
            return await thread_start.admit(self, args, auth)
        if action == thread_record.APPEND:
            return await thread_record.admit(self, args, auth)
        if action == "thread.append.v1":
            return await thread_composite.admit(self, args, auth)
        if action == "thread.append":
            return await thread_public_append.request(self, args, auth)
        if action in message_summaries.ACTIONS:
            return await message_summaries.request(self, action, args, auth)
        if action == "rebuild":
            return await self._rebuild(auth)
        if action == "brief":
            from thread_brief import brief
            try:
                return await brief(self, _target(args, brief=True), auth)
            except (FeatureReadTimeout, RetentionError, sqlite3.Error, OSError) as exc:
                raise ValueError("thread_ledger_source_unavailable") from exc

        # prompt.ask holds this same producer lock from admission through its separate store commit.
        releasing = action in {"thread.park", "thread.defer", "thread.finish", "thread.retire",
                               "thread.merge", "thread.lead.clear", "thread.lead.set"}
        closing = action in ("thread.finish", "thread.retire")
        splitting = action == thread_work.UNDO
        notify = getattr(self.server, "notify", None)
        assets = getattr(notify, "report_assets", None) if closing or splitting else None
        report_error = None
        lead = scope = None
        lock = nullcontext()
        identity = args.get("thread_id")
        if (releasing or splitting) and isinstance(identity, str):
            def current_binding(conn):
                if splitting:
                    target = thread_registry.canonical_thread_id(conn, identity)
                    return thread_leads.current_lead(conn, target), target
                current = thread_leads.current_lead(conn, identity)
                if not closing:
                    return current, None
                # Include a clear followed by a return to the same seat (or no seat).
                version = conn.execute("SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?",
                                       (identity,)).fetchone()[0]
                sources = thread_registry.thread_source_ids(conn, identity)
                return current, (version, sources, thread_work.assignments(conn, sources, "report"))
            def binding(conn):
                self._authorize(conn, action, auth)
                return current_binding(conn)
            lead, scope = await self.store.read_feature(binding)
            sessions = getattr(self.server, "sessions", None)
            if lead and sessions is not None:
                lock = sessions._lifecycle_lock(*sessions.split(lead["stream_id"]))

        import thread_promises
        promise_intent = (action in {thread_answer.ANSWER, "thread.reply", "thread.post"}
                          and thread_promises.enabled() and thread_promises.requested(args))
        design = (await thread_lead_publish.prepare_design(self, args, auth)
                  if action == "thread.post" and "dashboard_link" in args
                  else await thread_lead_publish.prepare_video(self, args, auth)
                  if action == "thread.post" and "attachment_ids" in args else None)

        finished = []
        withdrawals = []

        def dispatch(conn, external=None):
            nonlocal withdrawals
            if action in thread_home.READS:
                stream = self.composite_stream
                if action == thread_home.CENSUS:
                    role, _, _ = self._authorize(conn, action, auth)
                    if role == "operator":
                        thread_start._operator(self, auth)
                    elif role != "desk":
                        raise ValueError(UNAUTHORIZED)
                    return thread_home.census(conn, self)
                owner = thread_home.verified_home(conn, self, stream, auth)
                if not owner:
                    raise ValueError("thread_not_found")
                if action == thread_home.RESOLVE:
                    ledger_anchor = args.get("ledger_anchor")
                    if ledger_anchor is not None:
                        if args.get("message_id") is not None:
                            raise ValueError("thread_not_found")
                        _home_history_rows(conn, self, stream, owner, identity, auth, limit=1, anchor_key=ledger_anchor)
                        return {"thread_id": owner, "stream_id": stream, "source_thread_id": identity,
                                "earlier_history": True, "ledger_anchor": ledger_anchor}
                    resolved = thread_home.resolve_anchor(conn, stream, owner, identity, args.get("message_id"))
                    source_id = resolved["source_thread_id"]
                    resolved["earlier_history"] = (tags.setting(conn, tags.SHARED_HOME_HISTORY) == "on"
                                                   and thread_home.earlier_source(conn, stream, owner, source_id))
                    message_id = resolved.get("message_id")
                    if resolved["earlier_history"] and message_id:
                        kind = "publication" if message_id.startswith("publication:") else "operator_message"
                        key = message_id.removeprefix("publication:") if kind == "publication" else message_id
                        row = conn.execute("""SELECT happened_at,subject_id,subject_kind,subject_stream
                            FROM v2_thread_entries WHERE subject_kind=? AND subject_stream=? AND subject_id=?""",
                                           (kind, stream, key)).fetchone()
                        if row:
                            resolved["ledger_anchor"] = timeline_key(row)
                    return resolved
                rows, more = _timeline_page(
                    _home_history_rows, conn, self, stream, owner, identity, auth, limit=args.get("limit", 50),
                    after_key=args.get("after_key"), anchor_key=args.get("anchor_key"))
                enrich_timeline(conn, self, rows, identity, "operator", auth, True)
                return {"stream_id": stream, "source_thread_id": identity, "has_more": more,
                        "entries": rows, "next_key": timeline_key(rows[-1]) if rows else None}
            if action == thread_start.STATUS:
                return thread_start.status(conn, self, args, auth)
            if action == thread_reconciliation.ACTION:
                role, actor, generation = self._authorize(conn, action, auth)
                if role != "desk":
                    raise ValueError(UNAUTHORIZED)
                return thread_reconciliation.request(conn, self, args, (actor, generation))
            if action == thread_answer.PENDING:
                return thread_answer.pending(conn, self, args, auth)
            if action == thread_answer.READ:
                return thread_answer.read(conn, self, args, auth)
            if action == thread_answer.ANSWER:
                if promise_intent:
                    raise ValueError("thread_promise_direct_required")
                return thread_answer.answer(conn, self, args, auth)
            if action in thread_record.READS:
                return thread_record.read(conn, self, action, args, auth)
            if action == "thread.append.status":
                return thread_composite.status(conn, self, args, auth)
            if action == "thread.reply":
                if promise_intent:
                    raise ValueError("thread_promise_direct_required")
                return thread_answer.answer(conn, self, args, auth, delegated=True)
            if action == "thread.post":
                return thread_lead_publish.post(conn, self.composite_stream, args, auth, ledger=self, design=design)
            if action == "thread.file" and "filing_mode" in args:
                role, actor, generation = _actor_role(conn, self.composite, self.server, auth)
                return organization.file_home_lane(conn, self, args, actor, generation, role=role)
            role, actor, generation = self._authorize(conn, action, auth)
            if action == thread_home_route.TAKE_BACK:
                if role != "desk":
                    raise ValueError(UNAUTHORIZED)
                return thread_home_route.take_back(conn, self, args, actor, generation)
            if action == thread_home_route.READ:
                return thread_home_route.day(conn, self, args)
            if action == thread_status.READ:
                return thread_status.read(conn, self, args, role, actor, generation, auth)
            if action == thread_points.READ:
                return thread_points.read(conn, self, args, role, actor, generation, auth)
            if action == thread_status.UPDATE:
                return thread_status.update(conn, self, args, role, actor, generation)
            if action == thread_review.DUE:
                return thread_review.due(conn, self, args, role, actor)
            if action.startswith("thread."):
                thread_home.require_ordinary(conn, identity, args.get("survivor_id"))
            if action == thread_review.PLACE:
                if role == "desk" and thread_review_events.enabled(conn):
                    return thread_rolling.place(conn, self, args, (actor, generation), None, finished)
                return thread_review.place(conn, self, args, role, actor, generation)
            if action == thread_work.PREVIEW:
                if role not in {"desk", "operator"}:
                    raise ValueError(UNAUTHORIZED)
                thread_registry.require_enabled(conn)
                with ExitStack() as readers:
                    items, _ = thread_work.plan(conn, self, args, readers)
                    target = args["survivor_id"]
                    return dict(thread_id=identity, survivor_id=target, work_tags=items,
                                expected_revision=thread_registry.revision(conn, identity, self.questions_path),
                                expected_survivor_revision=thread_registry.revision(conn, target, self.questions_path))
            if action == "thread.proposal":
                if role != "desk":
                    raise ValueError(UNAUTHORIZED)
                question = thread_registry.lifecycle.proposal(conn, self.composite_stream, args.get("action"), args)
                return {"question": question}
            if action == "thread.file":
                return organization.file_thread(conn, self, args, actor, generation, role=role)
            if action == "thread.review":
                return organization.review(conn, self, actor)
            if action in thread_registry.ACTIONS:
                from thread_promises import handler, view
                retained = (role == "seat" and action == "thread.show" and isinstance(identity, str)
                            and not thread_leads.lead_may_read(conn, actor, generation, identity)
                            and handler(conn, actor, generation, identity)
                            and thread_registry.canonical_thread_id(conn, identity) == identity
                            and view(conn, self.composite_stream, identity, self.composite.owed.stamp()))
                if role == "seat" and not retained:
                    _require_lead(conn, actor, generation, args.get("thread_id"))
                if (releasing or splitting) and isinstance(identity, str) and current_binding(conn) != (lead, scope):
                    raise ValueError("thread_revision_conflict")
                if action == "thread.lead.set" and ({"key", "reference"} & args.keys()):
                    # The desk confirms the agent that is there. Nothing is assigned.
                    if role != "desk" or not all(isinstance(args.get(name), str) for name in ("stream", "key", "reference")):
                        raise ValueError(UNAUTHORIZED if role != "desk" else "thread_ready_invalid")
                    ready = thread_staffing.confirm_ready(conn, identity, args["stream"], args["key"], args["reference"],
                                                          (actor, generation))
                    return dict(ready, text=f"{args['stream']} is ready. The task for thread {identity} has ended.")
                if releasing or splitting:
                    thread_replace.guard(conn, identity, args.get("survivor_id"), deciding=action == "thread.lead.set")
                    if action == "thread.merge":
                        thread_leads.require_ruled(conn, identity, args.get("survivor_id"))
                desk = front_desk_spec(self.composite) if action == "thread.lead.set" else None
                if action == "thread.list" and args.get("overview") is True and args.get("include_context") is True:
                    overview = organization.overview(conn, self.composite_stream, args.get("state"), actor,
                                                     self.questions_path, browse=args.get("view") == "open_attention")
                    if role == "operator":
                        thread_chat.include_recent_activity(conn, overview["threads"], getattr(self.server, "sessions", None))
                        thread_rolling.project(conn, self, overview["threads"], auth)
                    if role == "operator" and thread_start.available(conn, self, auth):
                        overview["chat_spawn"] = True
                        if self.composite.enabled:
                            overview["start_protocol"] = thread_record.PROTOCOL
                            overview["media_protocol"] = thread_record.MEDIA_PROTOCOL
                    return overview
                if ((releasing or action == "thread.merge.preview") and thread_review_events.enabled(conn)
                        and isinstance(identity, str)):
                    thread_review_events.guard_home(conn, self, [identity, args.get("survivor_id")],
                                                    replacing=action == "thread.lead.set")
                previous_open = None
                if action == "thread.open" and isinstance(args.get("request_id"), str):
                    previous_open = conn.execute("SELECT thread_id FROM v2_threads WHERE stream_id=? AND request_id=?",
                                                 (self.composite_stream, args["request_id"])).fetchone()
                    if previous_open and thread_start.is_start(
                            thread_record.lookup(conn, args["request_id"]), self.composite_stream, previous_open[0]):
                        if role == "operator":
                            thread_record.operator(self, auth)
                        raise ValueError(thread_composite.CONFLICT)
                desk_merge = (role == "desk" and action in ("thread.merge", thread_work.UNDO)
                              and "ruling_id" not in args)
                if action == "thread.merge" and thread_review_events.enabled(conn):
                    # Merging requires a direct operator decision or an existing
                    # exact legacy ruling. A desk preview cannot authorize it.
                    desk_merge = False
                cleanup = None
                if "ruling_message_id" in args:
                    cleanup = organization.desk_cleanup(conn, self, action, args, role, actor, generation)
                reopened = "SELECT max(sequence) FROM v2_thread_events WHERE thread_id=? AND operation='reopened'"
                before = conn.execute(reopened, (identity,)).fetchone()[0] if action == "thread.reopen" else None
                result = thread_registry.request(conn, self.composite_stream, action, args, actor, generation,
                                                 desk_cleanup=cleanup is not None,
                                                 front_desk=desk,
                                                 desk_merge=desk_merge,
                                                 validate_split=(lambda c, a: thread_work.validate(c, self, a, external))
                                                 if splitting else None,
                                                 register_detached=(lambda c, source, assigned: thread_home.register_detached_source(
                                                     c, self, self.composite_stream, source, assigned)) if splitting else None,
                                                 questions_path=self.questions_path, report_error=report_error,
                                                 guard=lambda c, thread, filings=None: thread_review.guard_close(
                                                     c, self, thread, actor, filings=filings))
                if (action == "thread.reopen" and role == "desk"
                        and conn.execute(reopened, (identity,)).fetchone()[0] != before):
                    result = self._open_with_lead(conn, result, args, actor, generation)
                if action == "thread.lead.set" and role == "desk":
                    thread_chat.register_lead(conn, dict(result, stream_id=self.composite_stream))
                if cleanup is not None:
                    result["open_owed_ids"] = cleanup
                read_promises = False
                if role == "operator" and action in {"thread.show", "thread.lead.set"}:
                    try:
                        thread_record.operator(self, auth)
                    except ValueError:
                        pass
                    else:
                        read_promises = True
                if action in {"thread.show", "thread.lead.set"} and thread_direct.audience(conn, identity) is None:
                    # A scheduled deferral hides the lead in the ordinary show result.
                    assigned = (thread_leads.retained_lead(conn, identity)
                                if action == "thread.lead.set" and role == "desk" else None)
                    desk_handoff = (assigned and assigned["stream_id"] == args.get("stream")
                                    and handler(conn, assigned["stream_id"], assigned["generation"], identity))
                    if read_promises or retained or desk_handoff or handler(conn, actor, generation, identity):
                        promises = view(conn, self.composite_stream, identity, self.composite.owed.stamp())
                        if promises:
                            result["promises"] = promises
                            result["text"] += "".join(
                                f"\n{p['owed_id']} r{p['revision']} {p['label']} "
                                f"{'Overdue' if p['overdue'] else 'Due'} {p['due_at']}" for p in promises)
                if action in {"thread.merge.preview", "thread.merge"}:
                    thread_public_append.guard_unfiled_merge(conn, identity)
                    thread_record.guard_merge(conn, self, identity, args["survivor_id"])
                if action == "thread.lead.clear" and lead and thread_direct.audience(conn, identity) is None:
                    thread_staffing.require_task(conn, identity, thread_staffing.LOSS)
                if action in ("thread.lead.set", "thread.lead.clear") and lead != result.get("lead"):
                    thread_chat.file_replaced(conn, identity)
                if action in {"thread.open", "thread.reopen"} and role != "desk" and (args.get("lead") or args.get("home_lane")):
                    raise ValueError("thread_open_desk_only: only the desk opens a thread for a lead")
                if action == "thread.open" and role == "desk" and previous_open is None:
                    thread_public_append.record_public_open(conn, self.composite_stream,
                                                            result["thread_id"], actor, generation)
                    result = self._open_with_lead(conn, result, args, actor, generation)
                if releasing and isinstance(identity, str) and result.get("lead") != lead:
                    pending = thread_direct_answers.pending(conn, self.questions_path, lead)
                    if closing:
                        # Bound questions were checked by pre-close origin. A reused
                        # producer can still have open questions on another thread.
                        pending = [q for q in pending if "origin_thread_id" not in q.keys()
                                   or not q["origin_thread_id"]]
                    elif action in ("thread.lead.set", "thread.lead.clear", "thread.merge"):
                        pending = [q for q in pending if not thread_assets.follows_thread(conn, q, identity, lead)]
                    if pending:
                        raise ValueError("thread_question_pending")
                if action in ("thread.show", "thread.list") and args.get("include_context") is True:
                    for item in result.get("threads", [result]):
                        if thread_direct.audience(conn, item["thread_id"]) not in (None, actor):
                            continue
                        item["filing"] = organization.filing(conn, item["thread_id"])
                        if role == "seat" and action == "thread.show" and any(organization._lane_lead(
                                conn, self, item["thread_id"], source) == {"stream_id": actor, "generation": generation}
                                for source in organization.LANE_CHOICE_SOURCES):
                            # Only a proved producer's lead that may make the first filing sees lane names, nothing more.
                            item["lane_choices"] = organization.lane_choices(conn, self.composite_stream)
                            item["text"] = item.get("text", "") + "".join(f"\nlane {lane['lane_id']} {lane['title'] or ''}".rstrip()
                                                    for lane in item["lane_choices"])
                        if role == "operator" and action == "thread.show":
                            self.advertise_reply(conn, item, auth, args.get("append_protocol"))
                            thread_archive.advertise(conn, self, item, auth)
                            if item.get("chat") and read_promises:
                                from thread_promises import record_receipts
                                receipts = record_receipts(conn, self.composite_stream, item["thread_id"])
                                if receipts:
                                    item["promise_receipts"] = receipts
                            if item.get("pending_protocol") == thread_record.PROTOCOL:
                                thread_start.add_source_link(conn, self, item)
                            context = organization.question_context(conn, item["thread_id"], self.questions_path)
                            item["question_context"] = context["questions"]
                            item["waiting_for_operator"] = context["waiting"]
                            if read_promises:
                                thread_rolling.project(conn, self, [item], auth, include_recap=True)
                return result
            if action in thread_subscription.ACTIONS:
                return thread_subscription.request(conn, self.composite, action, args, actor=actor)
            if action in thread_request.ACTIONS:
                return thread_request.request(conn, self.composite, action, args,
                                              role=role, actor=actor, generation=generation)
            if action in {"tag.add", "tag.remove"}:
                entry = _find_subject(conn, args, role, actor, correcting=True,
                                      questions_path=self.questions_path)
                thread_home.require_ordinary_subject(conn, entry.subject)
                if thread_record.authorize_subject(conn, self, entry.subject, role, auth):
                    raise ValueError(thread_composite.CONFLICT)
                kinds = tags.routing_kinds(conn)
                if action == "tag.remove":
                    live = tags.live_tags(conn, entry.subject)
                target = tags.parse_tag(args.get("tag"), kinds)
                if target[0] == "thread":
                    thread_home.require_ordinary(conn, target[1])
                    if role == "desk" and action == "tag.add" and entry.subject[0] == "publication":
                        thread_home_route.leave_to_lead(conn, target[1])
                if action == "tag.add" and target == tags.GENERAL_QUESTION and any(
                        not tags.is_exclusive(live) for live in tags.live_tags(conn, entry.subject)):
                    # general_question may not join a work set; reclassify by removing the work tags first.
                    raise ValueError("thread_tag_invalid")
                primary_subject = (entry.subject[0] in {"operator_message", "publication"}
                                   and entry.subject[1] == self.composite_stream)
                require_reason = primary_subject
                none_reason = None
                if action == "tag.add":
                    if target == tags.NONE and require_reason and "none_reason" not in args:
                        raise ValueError("thread_tag_none_reason_required")
                    # A reason is a none decision; it rides only with none itself.
                    if "none_reason" in args and target != tags.NONE:
                        raise ValueError("thread_tag_invalid")
                    if "none_reason" in args:
                        none_reason = tags.normalize_none_reason(args["none_reason"])
                else:
                    # Removing the last live tag collapses the subject to none, so
                    # under required tagging it carries a none decision and needs a
                    # nonblank reason (atomic refusal without one). A reason on a
                    # non-collapsing removal has nowhere to land, so reject it.
                    collapses = target in live and len(live) == 1
                    if "none_reason" in args:
                        if not collapses:
                            raise ValueError("thread_tag_invalid")
                        none_reason = tags.normalize_none_reason(args["none_reason"])
                    if collapses and require_reason and none_reason is None:
                        raise ValueError("thread_tag_none_reason_required")
                sync = primary_subject and entry.subject[0] == "operator_message"
                prior_threads = _thread_destinations(conn, entry.subject)
                with thread_lead_delivery.first_tags(conn, self.composite_stream):
                    row = tags.apply_tag(conn, entry, target, action.split(".")[1],
                                         origin="correction", actor=actor, generation=generation,
                                         none_reason=none_reason,
                                         before_change=sync_pending_correction_conn if sync else None)
                if "context" in args:
                    if action != "tag.add":
                        raise ValueError("thread_question_context_invalid")
                    organization.link_context(conn, row, args["context"], self.composite_stream,
                                              self.questions_path, actor=actor)
                # Publication tags never determine the saved writer's origin.
                if sync and prior_threads and prior_threads != _thread_destinations(conn, entry.subject):
                    from assistant_thread_origins import affected_sequences
                    withdrawals = affected_sequences(conn, self.composite_stream, [entry.subject[2]])
                return {"episode": row, "text": _tag_line(row) if row else "No live tag matched."}
            if action == "setting.set":
                name = args.get("name")
                local_host = getattr(self.server, "local_host", None)
                if args.get("only_if_unset") is True:
                    # Setup offers the assistant's own model. A saved choice stays, and threads start on this host only.
                    current = tags.setting(conn, name)
                    if args.get("host") != local_host or conn.execute("SELECT 1 FROM kv WHERE k=?", (name,)).fetchone():
                        return {"name": name, "value": current, "text": f"{name} {current}"}
                operator_settings = (tags.APPEND_V2, tags.ASSET_WRITES, tags.LANE_OWNERSHIP,
                                     tags.LEGACY_CUTOFF, tags.PROTECTED_HOME, tags.SHARED_HOME_HISTORY,
                                     *DESK_SETTINGS)
                value = args.get("value")
                if name in DESK_SETTINGS and role == "desk":
                    if not thread_status_enforcement.authorize_desk_setting(conn, self, args, actor, generation):
                        return {"name": name, "value": value, "text": f"{name} {value}"}
                else:
                    if name in (*operator_settings, tags.EVOLUTION) and role != "operator":
                        raise ValueError(UNAUTHORIZED)
                    if name in operator_settings:
                        thread_record.operator(self, auth)
                    if name in DESK_SETTINGS and thread_status_enforcement.setting_changed(conn, name, value):
                        reason = args.get("reason") if name == tags.ROLLING else None
                        thread_status_enforcement.record_setting(
                            conn, name, actor, generation, tags.setting_value(name, value),
                            reason=reason.strip() if isinstance(reason, str) and reason.strip() else "Direct operator setting")
                if name == tags.PROTECTED_HOME:
                    value = thread_home.configure(conn, self, tags.setting_value(name, value), args, actor, external)
                if name == tags.SHARED_HOME_HISTORY and value == "on" and tags.setting(conn, tags.PROTECTED_HOME) == "off":
                    raise ValueError("assistant_home_unavailable")
                activating_status = (name == tags.STATUS_ENFORCEMENT and value == "on"
                                     and not thread_status_enforcement.enabled(conn))
                if name == tags.HOME_ROUTE:
                    thread_home_route.set_mode(conn, self, args, role, actor)
                activating_review = name == tags.ROLLING and value == "on" and not thread_review_events.enabled(conn)
                value = tags.set_setting(conn, name, value, host=local_host)
                if activating_review:
                    count = thread_review_events.activate(
                        conn, self, args.get("expected_review"), require_preview=role != "desk" or "expected_review" in args)
                    return {"name": name, "value": value, "reconciled": count, "text": f"{name} {value}, {count} queued"}
                if activating_status:
                    thread_status_enforcement.activate(conn)
                elif name == tags.STATUS_ENFORCEMENT and value == "off":
                    thread_status_reminders.retire_unsent(conn)
                elif name == tags.HOME_DISCUSSIONS and value == "off":
                    # Stop new effects. Retained rows remain evidence.
                    import home_discussion
                    home_discussion.switched_off(conn, self.composite_stream)
                if name in tags.ROLLING_REQUIRES:
                    thread_review_events.start_default(conn, self)
                text = f"{name} {value}"
                if name == tags.ENFORCE:
                    text += (" — classify pending inputs before first reply" if value == "on" else
                             " — compatibility mode for new inputs. Drain existing passes with pending-replies.")
                return {"name": name, "value": value, "text": text}
            reached, paused = progress(conn)
            heading = progress_text(reached, paused)
            result = {"reached": reached, "paused": paused}
            if action == "tags":
                subject = _find_subject(conn, args, role, actor,
                                        questions_path=self.questions_path, memory_root=self.memory_root)
                thread_home.require_ordinary_subject(conn, subject)
                thread_record.authorize_subject(conn, self, subject, role, auth)
                rows = tags.episodes(conn, subject)
                result.update(subject=list(subject), episodes=rows)
                lines = [_tag_line(row) for row in rows]
            elif action == "timeline":
                target = _target(args)
                if (target[0] == "stream" and target[1].startswith("thread:")
                        and tags.THREAD_ID.fullmatch(target[1].removeprefix("thread:"))):
                    raise ValueError("thread_target_invalid")
                if role == "seat" and target != ("stream", actor):
                    if target[0] != "thread":
                        raise ValueError(UNAUTHORIZED)
                    _require_lead(conn, actor, generation, target[1])
                full = args.get("full", False)
                if not isinstance(full, bool) or (full and target[0] != "thread"):
                    raise ValueError("thread_target_invalid")
                anchor = None
                subject = None
                if "anchor_key" in args:
                    if role != "operator":
                        raise ValueError(UNAUTHORIZED)
                    if (target[0] != "thread" or not full or type(args.get("limit")) is not int
                            or args["limit"] != 1 or "before" in args or "after_key" in args):
                        raise ValueError("thread_after_key_invalid")
                    anchor = _after_key(args["anchor_key"])
                    subject = (anchor[2], anchor[3], anchor[1])
                    thread_status.authorize_read(conn, self, target[1], role, actor, generation, auth)
                    source = thread_status.resolve_source(conn, self, target[1], actor, subject)
                    if source is None or source["happened_at"] != anchor[0]:
                        raise ValueError("thread_ledger_source_unavailable")
                entry_kind = args.get("kind")
                if entry_kind is not None and (not isinstance(entry_kind, str)
                                               or entry_kind not in tags.SUBJECT_KINDS | {
                                                   "lane_update", "delivery", "failure", "thread_event"}):
                    raise ValueError("thread_entry_kind_invalid")
                direct_reader = turns = None
                if role == "operator" and target[0] == "thread":
                    try:
                        direct_reader, turns = thread_public_append.timeline_reader(conn, self, target[1], auth)
                    except SOURCE_READ_ERRORS:
                        pass  # Unverified public origin or audience keeps the compact projection.

                page = dict(limit=args.get("limit", 50), before=args.get("before"), after_key=args.get("after_key"),
                            kinds=(entry_kind,) if entry_kind else None)
                if role == "seat" and target[0] == "thread":
                    rows, result["has_more"] = lead_view(
                        conn, self, target[1], actor, auth, lead=(actor, generation), full=full, **page)
                else:
                    rows, result["has_more"] = _timeline_page(
                        _with_turns(turns), conn, target, anchor_key=anchor, subjects=[subject] if subject else None, actor=actor,
                        exchanges=role in {"operator", "desk"}, **page)
                    enrich_timeline(conn, self, rows, target[1], role, auth, full, direct_reader)
                if anchor is not None and (len(rows) != 1 or tuple(timeline_key(rows[0])) != anchor
                                           or rows[0].get("full_text") is not True):
                    raise ValueError("thread_ledger_source_unavailable")
                result["entries"] = rows
                result["next_key"] = timeline_key(rows[-1]) if rows else None
                lines = [entry_line(row) for row in rows]
                if rows:
                    lines.append("next: --after-key '" + json.dumps(result["next_key"]) + "'")
            elif action == "audit" and args.get("outbox"):
                since = args.get("since")
                listing = delivery.outbox_audit(conn, _date(since) if since is not None else None)
                result["outbox"] = listing
                lines = delivery.outbox_audit_lines(listing)
            elif action == "audit":
                since = args.get("since")
                categories, waiting = audit_rows(conn, since)
                placement, notices, input_groups = thread_source_audit.audit(conn, since)
                reports = source_events.audit_reports(conn, since)
                coverage = delivery.audit(conn, since, outbound_subjects=source_events.outbound_subjects,
                                          inline_subject=source_events.inline_subject)
                from thread_delivery_cutover import audit as cutover_audit, wake_paths

                delivery_since = _date(since) if since is not None else None
                result["delivery_cutover"] = cutover_audit(conn, delivery_since)
                result["delivery_wake_paths"] = wake_paths(conn, delivery_since)
                result.update(categories=categories, rollback_wait=waiting, peer_ingress=placement,
                              report_coverage=reports, notice_coverage=notices,
                              input_source_coverage={"groups": input_groups}, delivery_coverage=coverage,
                              request_coverage=thread_request.audit(conn, since),
                              starts_without_thread=start_threads.audit(conn, delivery_since),
                              agent_turns=thread_turns.audit(conn),
                              delivery_entries="enabled",
                              memory_cursor=spec_change_cursor(conn))
                lines = _audit_lines(categories, waiting) + _peer_audit_lines(placement)
                lines.extend(_report_audit_lines(reports))
                lines.extend(_notice_audit_lines(notices))
                lines.extend(_source_coverage_lines("retained input source coverage", input_groups))
                lines.extend(_delivery_audit_lines(coverage))
                lines.extend(thread_request.audit_lines(result["request_coverage"]))
                lines.extend(start_threads.audit_lines(result["starts_without_thread"]))
                lines.append("agent turns: " + ", ".join(f"{count} {name}" for name, count in result["agent_turns"].items()))
                for surface, comparison in result["delivery_cutover"].items():
                    retired = f", {comparison['retired']} retired" if comparison["retired"] else ""
                    lines.append(f"resolver active {surface}: {comparison['admitted']} admissions, "
                                 f"{comparison['agree']} agree, {comparison['different']} differ{retired}")
                for timing in result["delivery_wake_paths"]:
                    subscriber = timing["lane"] or timing["role"]
                    lines.append(f"next wake {subscriber} {timing['path']}: "
                                 f"{timing['batches']} batches, {timing['members']} members")
                if self.shadow is not None:
                    import thread_shadow_audit
                    if self.shadow.available:
                        try:
                            comparison = thread_shadow_audit.audit(conn, _date(since) if since is not None else None)
                        except (sqlite3.Error, OSError):
                            log.exception("subsystem=thread_delivery_shadow action=audit_failed")
                            comparison = {"available": False}
                    else:
                        comparison = {"available": False}
                    result["delivery_shadow"] = comparison
                    lines.extend(thread_shadow_audit.lines(comparison))
            else:
                name = args.get("name")
                heartbeat = getattr(self.server, "desk_heartbeat", None) if name == tags.HEARTBEAT_MODE else None
                if heartbeat is not None:
                    value = heartbeat.settings(conn, heartbeat.desk(conn))["mode"]
                else:
                    value = tags.setting(conn, name)
                result.update(name=name, value=value)
                lines = [f"{name} {value}"]
                if name in tags.RETIRED:
                    result["retired"] = True
                    lines = [f"{name} {value} (retired)"]
            response = result | {"text": "\n".join([heading, *lines])}
            if action == "timeline" and args.get("include_milestones") is True:
                from server import WS_MAX_SIZE
                from thread_milestones import annotate

                base_frame = {"type": "thread_ledger.timeline.ok", **response}
                if args.get("request_id") is not None:
                    base_frame["request_id"] = args["request_id"]
                budget = max(0, WS_MAX_SIZE - len(json.dumps(base_frame).encode()))
                annotate(conn, self, rows, target, role,
                         dict(auth, current_operator=auth.get("milestone_operator")),
                         full=full, include_milestones=True, extra_byte_budget=budget)
            return response

        if action in WRITES:
            list_changed = False
            merged = None

            def mutate(conn):
                nonlocal list_changed, merged
                try:
                    with ExitStack() as external, conn:
                        conn.execute("BEGIN IMMEDIATE")
                        if (action in {"thread.finish", "thread.retire", "thread.merge"}
                                and thread_review_events.enabled(conn)):
                            if not self.questions_path:
                                raise ValueError(thread_status_enforcement.UNAVAILABLE)
                            try:
                                thread_work._external(external, self.questions_path, True)
                            except (sqlite3.Error, OSError) as exc:
                                raise ValueError(thread_status_enforcement.UNAVAILABLE) from exc
                        if action == "thread.merge":
                            from assistant_thread_origins import _accessible
                            if _accessible(conn, self.composite_stream, identity):
                                merged = identity
                        before = _list_marker(conn, action, identity)
                        result = dispatch(conn, external)
                        list_changed = before != _list_marker(conn, action, identity)
                except ValueError as exc:
                    if promise_intent:
                        from thread_promise_refusals import record
                        record(conn, getattr(self.composite, "owed", None), action, args, auth, exc)
                    raise
                if action == "setting.set" and result["name"].startswith("message.summary."):
                    self.store.summary_rule = message_summaries.rule(conn, self.composite_stream)
                if action == "setting.set" and result["name"] == tags.LEGACY_CUTOFF:
                    self.thread_home = result["value"] == "on"
                if action == "setting.set" and result["name"] == tags.PROTECTED_HOME:
                    self.protected_home = result["value"] != "off"
                if action == "setting.set" and result["name"] == tags.SHARED_HOME_HISTORY:
                    self.shared_home_history = result["value"] == "on"
                if action == "setting.set" and result["name"] == tags.START_REQUIRE:
                    self.start_required = result["value"] == "on"
                return result
            try:
                if design is not None:
                    from thread_promise_notices import writer
                    async with writer(self.store):
                        result = await self.store.commit_attachment_publication(
                            args.get("attachment_ids", []), self.composite_stream, design[1],
                            thread_lead_publish.writer(auth), mutate)
                elif splitting:
                    async with lock, AsyncExitStack() as stack:
                        try:
                            async with asyncio.timeout(0):
                                if assets:
                                    await stack.enter_async_context(assets._review_lock)
                                if notify:
                                    await stack.enter_async_context(notify._host_transfer_lock)
                        except TimeoutError as exc:
                            raise ValueError("thread_review_busy") from exc
                        result = await self.write(mutate, settle_on_cancel=True)
                elif action == "setting.set" and args.get("name") in {tags.PROTECTED_HOME, tags.ASSET_WRITES}:
                    async with self.store.front_desk_fence():
                        result = await self.write(mutate, settle_on_cancel=True)
                elif not closing:
                    async with lock:
                        result = await self.write(mutate)
                else:
                    async with lock, AsyncExitStack() as stack:
                        if assets and scope:
                            report_error = await _closing_reports(stack, assets, scope[1], scope[2])
                        result = await self.write(mutate, settle_on_cancel=True)
                    for notice in finished:
                        thread_finish_notice.announce(self, notice)
            except RetentionError as exc:
                raise ValueError("thread_ledger_source_unavailable") from exc
            if action in {"tag.add", "tag.remove"}:
                await self._notify_origins(withdrawals)
            elif merged:
                await self._notify_origins(thread_id=merged)
            elif list_changed or action in {"thread.merge", thread_work.UNDO}:
                # The state and lead of an existing thread can change a row's reply affordance.
                await self._notify_origins([], list_only=action == "thread.open")
            if action == "thread.reply" and args.get("next_final") is True:
                return result
            if action in thread_home_route.CHANGES or action == "setting.set" and result["name"] == tags.HOME_ROUTE:
                await self.publish_duties()
            if action == "thread.reply" and args.get("state") == "returned":
                return result
            if action in {"thread.post", "thread.reply"}:
                if result["stream_id"] == self.composite_stream:
                    # A retry of a historical standalone post must not echo it again.
                    if action == "thread.reply" or not result["duplicate"] or thread_promises.requested(args):
                        await thread_lead_publish.fanout(self.composite, result)
                elif action == "thread.post" and not result["duplicate"]:
                    await self._show_live(result)
                return thread_lead_publish.receipt(result)
            if action == "setting.set":
                await thread_home_route.show_direct_replies(self)
            if action == "setting.set" and result["name"] in {tags.PROTECTED_HOME, tags.SHARED_HOME_HISTORY}:
                if self.composite is not None and self.composite.sessions is not None:
                    await self.composite.sessions.emit_inventory(immediate=True)
            return result
        try:
            # Only local callbacks are named. The action already passed ACTIONS
            # validation, and list views use the same fixed labels as dispatch.
            label = request_action_label(action, args)

            def named_read(fn):
                fn.__qualname__ += "." + label
                return fn

            # Merge checks and operator decision cards revalidate the same retained
            # sources as close. Use the history reader for that snapshot.
            decision_context = (auth.get("operator_authenticated") is True and args.get("include_context") is True
                                and (action == "thread.show"
                                     or action == "thread.list" and args.get("overview") is True))
            history = (action in {"tags", "audit", "thread.append.status", thread_record.STATUS,
                                  thread_start.STATUS, thread_answer.READ, thread_status.READ, thread_points.READ,
                                  thread_review.DUE, "thread.merge.preview"}
                       or action in (thread_home.HISTORY, "thread.review")
                       or (action == "thread.list" and args.get("view") == "open_attention"
                           and args.get("overview") is True and args.get("include_context") is True)
                       or (action == "timeline" and args.get("full") is True))
            if decision_context and not history:
                @named_read
                def rolling_enabled(conn):
                    return thread_review_events.enabled(conn)

                history = await self.store.read_feature(rolling_enabled)

            # The switch can change between routing and admission. Check the
            # actual fast snapshot before any archive-dependent work begins.
            needs_history = object()

            @named_read
            def operation(conn):
                if decision_context and not history and thread_review_events.enabled(conn):
                    return needs_history
                return dispatch(conn)

            result = await self.store.read_feature(operation, slow=history)
            if result is needs_history:
                history = True
                result = await self.store.read_feature(operation, slow=True)
            if action == thread_answer.READ:
                # Recheck after the history snapshot in case the assignment changed during paging.
                @named_read
                def confirm_answer(conn):
                    return thread_answer.confirm(conn, self, args, auth, result["entries"])

                await self.store.read_feature(confirm_answer)
            if action == thread_points.READ:
                @named_read
                def confirm_points(conn):
                    role, actor, generation = self._authorize(conn, action, auth)
                    thread_points.confirm(conn, self, args, role, actor, generation, auth, result)
                await self.store.read_feature(confirm_points, slow=True)
            if action == thread_status.READ:
                @named_read
                def confirm(conn):
                    role, actor, generation = self._authorize(conn, action, auth)
                    thread_status.confirm(conn, self, identity, role, actor, generation, auth, result)
                await self.store.read_feature(confirm, slow=True)
            if (action == "thread.list" and args.get("overview") is True
                    and args.get("include_context") is True and auth.get("operator_authenticated") is True):
                @named_read
                def read_previews(conn):
                    role, actor, _ = self._authorize(conn, action, auth)
                    return thread_status.list_previews(conn, self, result["threads"], role, actor, auth)

                @named_read
                def confirm_previews(conn):
                    role, actor, _ = self._authorize(conn, action, auth)
                    return thread_status.confirm_list_previews(conn, self, result["threads"], candidates,
                                                               role, actor, auth)

                try:
                    candidates = await self.store.read_feature(read_previews, slow=True, deadline_s=1.0)
                    if candidates:
                        previews = await self.store.read_feature(confirm_previews, slow=True, deadline_s=1.0)
                        thread_status.attach_list_previews(result, previews, args)
                except (FeatureReadTimeout, RuntimeError, *thread_status.SOURCE_ERRORS):
                    # Optional historical proof must never discard the ordinary list.
                    pass
                # Even an attention-only row can reveal an open question.
                # Confirm the current operator after every optional read, before returning.
                try:
                    thread_record.operator(self, auth)
                except ValueError as exc:
                    raise ValueError(UNAUTHORIZED) from exc
            if action == "timeline" and "anchor_key" in args:
                # Re-run the same exact full read on a fresh snapshot. A still
                # visible compact source does not retain full-body authority.
                result = await self.store.read_feature(operation, slow=True)
            if action == "audit" and not args.get("outbox"):
                unread = await asyncio.to_thread(unread_spec_changes, self.memory_root, result.pop("memory_cursor"))
                result["commits_not_yet_read"] = unread
                coverage = unread if unread is not None else "unavailable"
                result["text"] += f"\ncommits not yet read {coverage}"
            return result
        except (FeatureReadTimeout, RetentionError, sqlite3.Error, OSError) as exc:
            raise ValueError("thread_ledger_source_unavailable") from exc

    async def _rebuild(self, auth):
        cutoff = tags.timestamp()
        stream = self.composite_stream

        reached_sources = ("routes", "publications", *source_events.REBUILD_SOURCES)

        def bounds(conn):
            self._authorize(conn, "rebuild", auth)
            names = ("started", *reached_sources)
            placeholders = ",".join("?" for _ in names)
            return {row["source"]: (row["position"], row["happened_at"]) for row in conn.execute(
                f"SELECT source,position,happened_at FROM v2_thread_filing_state WHERE source IN ({placeholders}) "
                "AND subject_stream='' AND subject_id=''", names)}

        def prepare(conn):
            self._authorize(conn, "rebuild", auth)
            try:
                return _rebuild_rows(conn, cutoff, after, questions_path=self.questions_path)
            except SOURCE_READ_ERRORS as exc:
                raise ValueError("thread_rebuild_source_unavailable") from exc

        def prepare_reached(conn):
            self._authorize(conn, "rebuild", auth)
            try:
                return _rebuild_reached_page(conn, source, position, through, start, cutoff, stream)
            except SOURCE_READ_ERRORS as exc:
                raise ValueError("thread_rebuild_source_unavailable") from exc

        rows = []
        after = ("", "", "")
        try:
            reached = await self.store.read_feature(bounds)
            while True:
                page, memory_subjects, subjects = await self.store.read_feature(prepare, slow=True)
                rows.extend(page)
                if memory_subjects:
                    rows.extend(await asyncio.to_thread(
                        _rebuild_spec_changes, self.memory_root, memory_subjects, cutoff,
                    ))
                if len(subjects) < REBUILD_PAGE_SIZE:
                    break
                after = subjects[-1]
            if "started" in reached:
                start = tags.instant(reached["started"][1]).replace(microsecond=0)
                for source in reached_sources:
                    through = reached.get(source, (0, None))[0]
                    position = 0
                    while position < through:
                        page, position = await self.store.read_feature(prepare_reached, slow=True)
                        rows.extend(page)
        except (FeatureReadTimeout, RetentionError, sqlite3.Error, OSError) as exc:
            raise ValueError("thread_rebuild_source_unavailable") from exc

        def swap(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                self._authorize(conn, "rebuild", auth)
                thread_review_events.rebuild_missing(conn, self, rows, cutoff)
                conn.execute("DELETE FROM v2_thread_entries WHERE written_at<=?", (cutoff,))
                conn.executemany(tags.INSERT_ENTRY + " ON CONFLICT DO NOTHING", rows)
                entries = conn.execute(
                    "SELECT entry_kind, source_missing, count(*) FROM v2_thread_entries GROUP BY 1,2").fetchall()
                counts, missing = Counter(), Counter()
                for kind, gone, count in entries:
                    counts[kind] += count
                    if gone:
                        missing[kind] += count
                lines = [f"cutoff {cutoff}"]
                lines.extend(f"{kind} {count} ({missing[kind]} missing)" for kind, count in sorted(counts.items()))
                return {"cutoff": cutoff, "counts": dict(counts), "missing": dict(missing), "text": "\n".join(lines)}

        actor = store_host_transfer.actor_context.get()
        if actor is None or self.server is None:
            return await self.write(swap)
        async with self.server.host_transfer.actor_lock(actor):
            await self.store.require_current_actor(*actor)
            return await self.write(swap)
