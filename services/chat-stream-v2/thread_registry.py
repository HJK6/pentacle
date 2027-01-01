"""Named timelines. Only the event log supplies a thread's title and state."""

import hashlib
import json
import uuid

from store_assistant_binding import _seat_conn
from store_work_lanes import fd_backend_conn
import thread_leads as leads
import thread_home
import thread_lifecycle as lifecycle
import thread_tags as tags

WRITES = frozenset({"thread.open", "thread.rename", "thread.park", "thread.reopen", "thread.finish",
                    "thread.lead.set", "thread.lead.clear"}) | lifecycle.ACTIONS
READS = frozenset({"thread.show", "thread.list", lifecycle.PREVIEW})
ACTIONS = WRITES | READS


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_threads (
        thread_id TEXT PRIMARY KEY NOT NULL, stream_id TEXT NOT NULL,
        request_id TEXT, UNIQUE(stream_id, request_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_events (
        sequence INTEGER PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        operation TEXT NOT NULL,
        title TEXT, actor TEXT NOT NULL, actor_generation TEXT, created_at TEXT NOT NULL,
        CHECK((title IS NOT NULL) = (operation IN ('opened','renamed'))))""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_events_thread
        ON v2_thread_events(thread_id,sequence)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_lead_events (
        sequence INTEGER PRIMARY KEY REFERENCES v2_thread_events(sequence),
        lead_stream_id TEXT, lead_generation TEXT, previous_stream_id TEXT, previous_generation TEXT,
        CHECK((lead_stream_id IS NULL) = (lead_generation IS NULL)),
        CHECK((previous_stream_id IS NULL) = (previous_generation IS NULL)))""")
    lifecycle.initialize(conn)
    thread_home.initialize(conn)


def evolution_writes():
    # thread.evolution.writes is retired at off. General filing and private direct starts and
    # relaunches were reachable only with it on and stay refused until they are deleted.
    return False


def require_evolution(conn):
    if not evolution_writes():
        raise ValueError("thread_evolution_disabled")


def require_enabled(conn):
    # thread.tags.kinds is retired with the thread kind, so threads are always enabled.
    # Callers are removed with the thread_direct cleanup in wave 3.
    return None


def resolve(conn, identity):
    row = conn.execute("""SELECT e.*, l.lead_stream_id, l.lead_generation,
        l.previous_stream_id, l.previous_generation FROM v2_thread_events e
        LEFT JOIN v2_thread_lead_events l USING(sequence) WHERE e.sequence=?""", (identity,)).fetchone()
    if row is None:
        return None
    pointer = {key: row[key] for key in ("thread_id", "sequence", "actor_generation")}
    text = row["title"] or ""
    if row["operation"] in ("lead_set", "lead_cleared"):
        text = "lead record incomplete"
        if row["operation"] == "lead_set" and row["lead_stream_id"] and row["lead_generation"]:
            text = f"{row['lead_stream_id']} @ {row['lead_generation']}"
            if row["previous_stream_id"]:
                text += f" replaces {row['previous_stream_id']} @ {row['previous_generation']}"
        elif row["operation"] == "lead_cleared" and row["previous_stream_id"]:
            text = f"{row['previous_stream_id']} @ {row['previous_generation']}"
    return tags.Entry(("thread_event", "", str(row["sequence"])), "thread_event", row["created_at"],
                      row["actor"], text, pointer, detail=row["operation"])


# A newer writer may have added other events. Keep them on the timeline
# while deriving each field only from operations that set it.
CURRENT = f"""SELECT t.thread_id, t.stream_id,
    (SELECT title FROM v2_thread_events WHERE thread_id=t.thread_id AND operation IN ('opened','renamed')
        ORDER BY sequence DESC LIMIT 1) AS title,
    (SELECT CASE WHEN operation IN ('opened','reopened','merge_undo_open') THEN 'open'
        WHEN operation IN ('merged','merge_undo_finished') THEN 'finished' ELSE operation END
        FROM v2_thread_events WHERE thread_id=t.thread_id AND operation IN ({lifecycle.STATE_EVENTS})
        ORDER BY sequence DESC LIMIT 1) AS state
    FROM v2_threads t WHERE t.stream_id=?"""


def thread_membership(conn, thread_id):
    """Return the effective thread and the event that joined this source to it."""
    row = conn.execute("""SELECT e.operation,d.survivor_id,e.sequence FROM v2_thread_events e
        LEFT JOIN v2_thread_lifecycle_events d USING(sequence) WHERE e.thread_id=?
        AND e.operation IN ('merged','merge_undo_open','merge_undo_finished')
        ORDER BY e.sequence DESC LIMIT 1""", (thread_id,)).fetchone()
    if row and row["operation"] == "merged":
        if not row["survivor_id"]:
            raise ValueError("thread_merge_record_incomplete")
        return row["survivor_id"], row["sequence"]
    return thread_id, 0


def canonical_thread_id(conn, thread_id):
    return thread_membership(conn, thread_id)[0]


def thread_source_ids(conn, thread_id):
    survivor = canonical_thread_id(conn, thread_id)
    rows = conn.execute("""SELECT DISTINCT e.thread_id FROM v2_thread_lifecycle_events d
        JOIN v2_thread_events e USING(sequence) WHERE d.survivor_id=? ORDER BY e.thread_id""", (survivor,))
    return [survivor, *(row[0] for row in rows if canonical_thread_id(conn, row[0]) == survivor)]


def revision(conn, thread_id, questions_path=None, *, answers=True):
    """What a reader has to give back to change the thread. What was read before the update to this version fits no more."""
    return hashlib.sha256(json.dumps([state(conn, thread_id, questions_path, answers=answers), *lifecycle.later_words(conn, [""])]).encode()).hexdigest()


def state(conn, thread_id, questions_path=None, *, answers=True):
    """Opaque version of the thread history and current activity across its sources.

    Without `answers` an answered question counts as the open one it was. A new or withdrawn one still counts."""
    sources = thread_source_ids(conn, thread_id)
    identities = json.dumps(sources)
    events = [row[0] for row in conn.execute("""SELECT e.sequence FROM v2_thread_events e
        LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
        WHERE e.thread_id IN (SELECT value FROM json_each(?))
        OR d.survivor_id IN (SELECT value FROM json_each(?)) ORDER BY e.sequence""", (identities, identities))]
    memberships, said, automatic = [], [], {}
    for row in conn.execute("""SELECT id,retired_at,subject_stream,subject_id,subject_kind='direct_message' AND retired_at IS NULL
            AND id>(SELECT coalesce(max(json_extract(intent_json,'$.tag')),id) FROM v2_thread_finish_decisions WHERE request_id=?),
            CASE WHEN origin='event' AND retired_at IS NULL THEN subject_kind END
            FROM v2_thread_tags WHERE target_kind='thread' AND target_id IN (SELECT value FROM json_each(?)) ORDER BY id""",
            (lifecycle.LATER, identities)):
        if row[4]:
            said.append((row[2], row[3]))
        else:
            memberships.append((row[0], row[1]))
            if row[5] in ("question", "answer"):
                automatic[row[0]] = (row[5], row[3])
    contexts = [tuple(row) for row in conn.execute("""SELECT c.tag_id,c.input_id,c.prior_question_id,
        c.change_id,c.input_stream FROM v2_thread_question_context c JOIN v2_thread_tags t ON t.id=c.tag_id
        WHERE t.target_kind='thread' AND t.target_id IN (SELECT value FROM json_each(?))
        AND t.subject_kind='question' AND t.retired_at IS NULL ORDER BY c.tag_id""", (identities,))]
    from thread_direct import activity
    from thread_native import chat_input
    version = [thread_id, events, memberships, *lifecycle.later_words(conn, sources)]
    # A message in the agent's Chat counts from its arrival. That it is filed later is no news.
    version.extend(sorted({*said, *(row[:2] for row in chat_input(conn, sources))}))
    if contexts:
        version.append(contexts)
    for identity in sources:
        version.extend(activity(conn, identity))
    if questions_path:
        # A producer can ask before the ledger filing pass links its question.
        producers = [lead["stream_id"] for key in sources if (lead := leads.current_lead(conn, key))]
        linked = [r[0] for r in conn.execute("""SELECT subject_id FROM v2_thread_tags
                WHERE target_kind='thread' AND target_id IN (SELECT value FROM json_each(?))
                AND subject_kind='question' AND retired_at IS NULL""", (identities,))]
        linked.extend(r[0] for r in conn.execute("""SELECT d.question_id FROM v2_thread_direct_answers d
                JOIN v2_thread_direct_attempts a USING(attempt_id) JOIN v2_thread_direct_turns t USING(turn_id)
                WHERE t.thread_id IN (SELECT value FROM json_each(?))""", (identities,)))
        # A lead can leave before its first filing pass. Use the producer index
        # for former leads too, but only count their questions bound to a source.
        former = {seat for seat, _, _ in leads.terms(conn, sources)} - set(producers)
        if producers or linked or former:
            with tags.open_questions(questions_path) as db:
                counted = set()
                origin = "origin_thread_id" if former and any(
                    r[1] == "origin_thread_id" for r in db.execute("PRAGMA table_info(agent_questions)")) else "NULL"
                for row in db.execute(f"""SELECT question_id,state,answered_at,producer_stream_id,{origin}
                    FROM agent_questions WHERE producer_stream_id IN (SELECT value FROM json_each(?))
                    OR question_id IN (SELECT value FROM json_each(?))
                    OR (producer_stream_id IN (SELECT value FROM json_each(?))
                        AND {origin} IN (SELECT value FROM json_each(?))) ORDER BY question_id""",
                    (json.dumps(producers), json.dumps(linked), json.dumps(sorted(former)), identities)):
                    version.append(tuple(row[:3]) if answers or row[1] not in ("answered", "consumed") else (row[0], "open", None))
                    # A linked question counts its answer even after the lead changes.
                    counted.add(("answer", row[0]))
                    if row[3] in producers or row[4] in sources:
                        counted.add(("question", row[0]))
                # A later automatic tag adds no new input. A correction or removal still does.
                if automatic:
                    memberships[:] = [item for item in memberships if automatic.get(item[0]) not in counted]
    return hashlib.sha256(json.dumps(version).encode()).hexdigest()


def _projection(conn, row, questions_path=None):
    identity = row["thread_id"]
    canonical = canonical_thread_id(conn, identity)
    return dict(row) | lifecycle.projection(conn, identity) | {
        "revision": revision(conn, identity, questions_path), "canonical_thread_id": canonical,
        "merged_into": canonical if canonical != identity else None,
    }


def _show(conn, stream, identity, *, allow_unregistered=False, questions_path=None):
    if not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity):
        raise ValueError("thread_id_invalid")
    from thread_lead_delivery import describe, latest

    decision = latest(conn, stream, identity)
    row = conn.execute(CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
    if row is None:
        if allow_unregistered and decision:
            return {"thread_id": identity, "state": "unregistered", "delivery": decision,
                    "text": f"{identity} unregistered\n" + describe(decision)}
        raise ValueError("thread_not_found")
    lead = leads.current_lead(conn, identity)
    qualifies = lead is not None and leads.lead_may_read(conn, lead["stream_id"], lead["generation"], identity)
    projection = _projection(conn, row, questions_path)
    text = _line(projection) + "\nLead "
    if lead:
        status = "qualifies" if qualifies else "does not qualify"
        text += f"{lead['stream_id']} @ {lead['generation']} ({status})"
    else:
        text += "none"
    if decision:
        text += "\n" + describe(decision)
    import thread_reply_duty
    replies, lines = thread_reply_duty.show(conn, stream, identity)
    return projection | replies | {"lead": lead, "lead_qualifies": qualifies, "delivery": decision, "text": "\n".join([text, *lines])}


def shared_view(row):
    # Construct a new public summary. The owner text embeds lead, delivery
    # and reply details, and future owner fields must stay private by default.
    from thread_direct import PRIVATE_TITLE
    summary = {key: row[key] for key in ("thread_id", "state", "canonical_thread_id", "merged_into")}
    summary["title"] = PRIVATE_TITLE
    if "text" in row:
        summary["text"] = _line(summary)
    return summary


def _line(row):
    text = f"{row['thread_id']} {row['state']} {row['title']}"
    if row.get("merged_into"):
        text += f" → {row['merged_into']}"
    if row.get("return"):
        event = row["return"]
        text += f" (return {event['due_at'] or 'on event'})"
    return text


def _title(value):
    if not isinstance(value, str) or not value.strip() or tags.REASON_CONTROL.search(value):
        raise ValueError("thread_title_invalid")
    return value.strip()


def _set_lead(conn, current, sid, actor, generation, front_desk):
    identity = current["thread_id"]
    if current["state"] != "open" and not lifecycle.scheduled_deferral(conn, identity):
        raise ValueError("thread_transition_invalid")
    seat = _seat_conn(conn, sid) if isinstance(sid, str) else None
    if (not seat or sid == current["stream_id"] or fd_backend_conn(conn, sid, front_desk)
            or not leads.seat_active(conn, sid, seat["session_generation"])):
        raise ValueError("thread_lead_seat_ineligible")
    from thread_direct import membership
    if membership(conn, sid) not in (None, current["thread_id"]):
        raise ValueError("thread_lead_seat_ineligible")
    target_generation = seat["session_generation"]
    if leads.handoff_in_flight(conn, sid, target_generation):
        raise ValueError("thread_lead_handoff_in_flight")
    if leads.lead_thread_of(conn, sid) not in (None, identity):
        raise ValueError("thread_lead_seat_busy")
    previous = leads.retained_lead(conn, identity)
    if previous != {"stream_id": sid, "generation": target_generation}:
        leads.write_lead_set(conn, identity, sid, target_generation, previous, actor, generation)


def request(conn, stream, action, args, actor, generation, *, front_desk=None, questions_path=None, report_error=None,
            desk_merge=False, desk_cleanup=False, validate_split=None, register_detached=None, guard=None):
    require_enabled(conn)
    if not stream:
        raise ValueError("thread_composite_unavailable")
    if action == "thread.list":
        state = args.get("state")
        if state is not None and state not in ("open", "parked", "finished"):
            raise ValueError("thread_state_invalid")
        rows = [_projection(conn, row, questions_path) for row in conn.execute(
                    CURRENT + " AND " + thread_home.VISIBLE_THREAD + " ORDER BY t.rowid DESC", (stream,))
                if state is None or row["state"] == state]
        from thread_direct import audience
        rows = [shared_view(row) if audience(conn, row["thread_id"]) not in (None, actor) else row for row in rows]
        return {"threads": rows, "text": "\n".join(map(_line, rows)) or "No threads."}

    title = None
    if action == "thread.open":
        title = _title(args.get("title"))
        request_id = args.get("request_id")
        if request_id is not None:
            if not isinstance(request_id, str) or not request_id.strip():
                raise ValueError("thread_request_id_invalid")
            previous = conn.execute("SELECT thread_id FROM v2_threads WHERE stream_id=? AND request_id=?",
                                    (stream, request_id)).fetchone()
            if previous:
                return request(conn, stream, "thread.show", {"thread_id": previous[0]}, actor, generation,
                               questions_path=questions_path)
        identity = "thr-" + uuid.uuid4().hex
        conn.execute("INSERT INTO v2_threads(thread_id,stream_id,request_id) VALUES (?,?,?)",
                     (identity, stream, request_id))
        operation = "opened"
    else:
        identity = args.get("thread_id")
        thread_home.require_ordinary(conn, identity, args.get("survivor_id"))
        current = _show(conn, stream, identity, allow_unregistered=action == "thread.show",
                        questions_path=questions_path)
        from thread_direct import audience
        owner = audience(conn, identity)
        if action == "thread.show":
            return shared_view(current) if owner and owner != actor else current
        if owner and (actor != owner or action in {"thread.rename", "thread.lead.set", "thread.lead.clear"}):
            raise ValueError("thread_direct_unauthorized")
        # Only the bound assistant can resume a finished discussion. Parked returns are unchanged.
        if action == "thread.reopen" and current["state"] == "finished" and generation is None:
            raise ValueError("thread_transition_invalid")
        if (action in lifecycle.ACTIONS or action == lifecycle.PREVIEW
                or action in lifecycle.LEGACY and lifecycle.governed(conn, identity, action, args)):
            return lifecycle.request(conn, stream, action, args, actor, generation, current,
                                     questions_path=questions_path, report_error=report_error,
                                     desk_merge=desk_merge, desk_cleanup=desk_cleanup,
                                     validate_split=validate_split if owner is None else None,
                                     register_detached=register_detached if owner is None else None, guard=guard)
        if action == "thread.finish":
            from thread_promises import guard_close
            guard_close(conn, stream, identity)
        if current["merged_into"] is not None:
            raise ValueError("thread_merged")
        if action == "thread.lead.set":
            _set_lead(conn, current, args.get("stream"), actor, generation, front_desk)
            return _show(conn, stream, identity, questions_path=questions_path)
        if action == "thread.lead.clear":
            previous = leads.retained_lead(conn, identity)
            if previous is None:
                return current
            leads.write_lead_clear(conn, identity, previous, actor, generation)
            return _show(conn, stream, identity, questions_path=questions_path)
        if action == "thread.rename":
            title = _title(args.get("title"))
            if title == current["title"]:
                # Naming a Plus thread its provisional first-message copy chooses that name.
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source='plus_provisional' AND subject_id=?",
                             (identity,))
                return current
            operation = "renamed"
        else:
            desired, operation, allowed = lifecycle.TRANSITIONS[action]
            if current["state"] == desired:
                return current
            if current["state"] not in allowed:
                raise ValueError("thread_transition_invalid")
            if action in {"thread.finish", "thread.park"}:
                from thread_home_route import open_duties
                if any(row["thread_id"] == identity for row in open_duties(conn, stream)):
                    raise ValueError("thread_pending_reply")

            if action == "thread.finish":
                from store_work_lanes import require_accountable_source_retained
                require_accountable_source_retained(conn, identity)
                lifecycle.check_close(conn, identity, questions_path, report_error, return_delegations=True)
                if guard:
                    guard(conn, identity)

    event = conn.execute("""INSERT INTO v2_thread_events
        (thread_id,operation,title,actor,actor_generation,created_at) VALUES (?,?,?,?,?,?)""",
        (identity, operation, title, actor, generation, tags.timestamp()))
    tags.ensure_entry(conn, resolve(conn, event.lastrowid))
    lifecycle.goes_on(conn, operation, actor, [identity], questions_path)
    if operation == "parked":
        from store_work_lanes import sync_accountable_staffing_conn
        sync_accountable_staffing_conn(conn, identity, event.lastrowid, actor, generation)
    return _show(conn, stream, identity, questions_path=questions_path)
