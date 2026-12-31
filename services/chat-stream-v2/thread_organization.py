"""Lane placement and review derived from existing thread events and live tags."""

import json
import sqlite3

from _shared.lane_hues import resolve_hue
from store_routing import DIRECT_PENDING, pending_input
import thread_lifecycle as lifecycle
import thread_home
import thread_leads
import thread_registry as registry
import thread_tags as tags


VISIBLE_SOURCE = """NOT EXISTS (
    SELECT 1 FROM v2_thread_direct_attempts a
    JOIN v2_thread_direct_turns d USING(turn_id)
    JOIN v2_thread_direct_starts s USING(thread_id)
    WHERE s.operator IS NOT ? AND a.stream_id IN
        (e.subject_stream, e.author, json_extract(CASE WHEN json_valid(e.pointer_json) THEN e.pointer_json END,'$.asker'),
         json_extract(CASE WHEN json_valid(e.pointer_json) THEN e.pointer_json END,'$.recipient_stream_id')))"""


def unanswered(conn, stream, actor, *, marks=()):
    """Return candidate physical thread IDs before canonical folding.

    Saved routes and unfiled Chat receipts span all streams. Callers must
    intersect with their authorized thread sources or visible registry rows.
    The stream and actor arguments filter tagged inputs below.
    """
    from thread_record import OUTSTANDING

    # V2 ownership follows the work tag on merge undo. A failed V1 launch
    # with no input is terminal, unlike an outstanding V2 request.
    result = {row[0] for row in conn.execute(f"""
        SELECT COALESCE((SELECT thread_id FROM v2_thread_work_tags
                         WHERE work_id='request:'||input_request_id), substr(stream_id,8))
        FROM {tags.ROUTE_TABLE} WHERE {OUTSTANDING}
        UNION
        SELECT substr(stream_id,8) FROM {tags.ROUTE_TABLE}
        WHERE stream_id GLOB 'thread:*' AND route_id GLOB 'thread-route-*'
          AND CASE WHEN json_valid(route_json) THEN json_extract(route_json,'$.admission_mode') END IS NOT 'thread_v2'
          AND answered_by_event_id IS NULL
          AND (error_code IS NULL OR error_code NOT IN ('not_delivered','failed_after_delivery'))
    """)}
    from thread_native import interrupted_unproven, unfiled
    result.update(unfiled(conn))
    # Acknowledged inputs still await a final. Apply the audience checks to live tags.
    for thread, kind, source, request, interrupted in conn.execute(f"""
        SELECT DISTINCT t.target_id,e.subject_kind,e.subject_stream,e.subject_id,
            e.subject_kind='direct_message' AND e.detail='unanswered'
        FROM v2_thread_tags t
        JOIN v2_thread_entries e USING(subject_stream,subject_kind,subject_id)
        WHERE t.target_kind='thread' AND t.retired_at IS NULL
          AND {VISIBLE_SOURCE} AND {thread_home.VISIBLE_SUBJECT}
          AND ((e.subject_kind='operator_message' AND e.subject_stream=? AND {pending_input("e.subject_stream", "e.subject_id")})
          OR (e.subject_kind='direct_message' AND EXISTS (
            SELECT 1 FROM v2_thread_filing_state f WHERE f.source='reply'
              AND f.subject_stream=e.subject_stream AND f.subject_id=e.subject_id AND {DIRECT_PENDING})))
    """, (actor, stream)):
        if (kind, source, request) in marks:
            continue
        if thread not in result and not (interrupted and interrupted_unproven(conn, source, request)):
            result.add(thread)
    return result


def overview(conn, stream, state, actor, path, *, browse=False):
    """One registry snapshot, batch placement and activity. Revision work stays on show."""
    registry.require_enabled(conn)
    if not stream:
        raise ValueError("thread_composite_unavailable")
    if state is not None and state not in ("open", "parked", "finished"):
        raise ValueError("thread_state_invalid")
    canonical = {}
    for identity, operation, target in conn.execute("""SELECT e.thread_id,e.operation,l.survivor_id
            FROM v2_thread_events e LEFT JOIN v2_thread_lifecycle_events l USING(sequence)
            WHERE operation IN ('merged','merge_undo_open','merge_undo_finished') ORDER BY e.sequence"""):
        canonical[identity] = target if operation == "merged" else identity
    direct = dict(conn.execute("SELECT thread_id,operator FROM v2_thread_direct_starts"))
    private = {key for key, owner in direct.items() if owner != actor}
    items, activity, placements, linked = [], {}, {}, {}
    visible_sources = set()
    for row in conn.execute(registry.CURRENT + " AND " + thread_home.VISIBLE_THREAD + " ORDER BY t.rowid DESC", (stream,)):
        key = row["thread_id"]
        survivor = canonical.get(key, key)
        if not survivor:
            raise ValueError("thread_merge_record_incomplete")
        if key not in private and survivor not in private:
            visible_sources.add(key)
        if state is not None and state != row["state"]:
            continue
        item = dict(row, canonical_thread_id=survivor, merged_into=survivor if survivor != key else None)
        items.append(registry.shared_view(item) if key in private or survivor in private else item)

    for row in conn.execute("""WITH latest AS (
            SELECT thread_id,max(sequence) AS sequence FROM v2_thread_events
            WHERE operation='filed' GROUP BY thread_id)
            SELECT l.thread_id,l.sequence,e.actor_generation,t.target_kind,t.target_id,a.hue
            FROM latest l JOIN v2_thread_events e USING(sequence)
            LEFT JOIN v2_thread_tags t ON t.subject_kind='thread_event' AND t.subject_stream=''
                AND t.subject_id=CAST(l.sequence AS TEXT) AND t.retired_at IS NULL
            LEFT JOIN v2_assistant_composite_lanes a ON t.target_kind='lane' AND a.lane_id=t.target_id
            ORDER BY l.sequence,t.id"""):
        placement = placements.setdefault(
            row[0],
            dict(
                sequence=row[1],
                operator_override=row[2] is None,
                mark=row[0],
                home_lane=None,
                linked_lanes=[],
                goal=None,
                color_key="gray",
            ),
        )
        if row[3] == "lane":
            if placement["home_lane"] is None:
                placement.update(home_lane=row[4], color_key=resolve_hue(row[5]) or "gray")
            else:
                placement["linked_lanes"].append(row[4])
        elif row[3] == "goal":
            placement["goal"] = row[4]

    # Group ordinary activity in target index order. Only questions need a
    # second key, shared across streams. Sort the reduced groups for linking.
    for source, stamp, question in conn.execute(
        f"""
            WITH visible AS NOT MATERIALIZED (
                SELECT t.target_id,t.subject_kind,t.subject_id,e.happened_at
                FROM v2_thread_tags t JOIN v2_thread_entries e USING(subject_stream,subject_kind,subject_id)
                WHERE t.target_kind='thread' AND t.retired_at IS NULL AND e.subject_kind!='thread_event'
                  AND {VISIBLE_SOURCE} AND {thread_home.VISIBLE_SUBJECT}
            )
            SELECT thread_id,max(created_at),NULL FROM v2_thread_events GROUP BY thread_id
            UNION ALL
            SELECT json_extract(route_json,'$.thread_id'),max(created_at),NULL
            FROM v2_assistant_composite_routes WHERE route_id GLOB 'thread-route-*'
              AND routing_state='queued' GROUP BY stream_id
            UNION ALL
            SELECT * FROM (
                SELECT target_id,max(happened_at),NULL AS question
                FROM visible WHERE subject_kind!='question' GROUP BY target_id
                UNION ALL
                SELECT target_id,max(happened_at),subject_id
                FROM visible WHERE subject_kind='question' GROUP BY target_id,subject_id
                ORDER BY target_id,question
            )""",
        (actor,),
    ):
        if source in private:
            continue
        key = canonical.get(source, source)
        activity[key] = max(stamp, activity.get(key, ""))
        if question:
            linked.setdefault(question, set()).add(key)
    waiting = set()
    browsing = browse and state is None
    waiting_known = False
    if path is not None:
        try:
            with tags.open_questions(path) as db:
                # Origin is recorded before the tagging pass. Respect the
                # current work assignment if a merge has since been undone.
                origin_available = any(r[1] == "origin_thread_id" for r in db.execute("PRAGMA table_info(agent_questions)"))
                if origin_available:
                    moved = {k.removeprefix("question:"): dest for k, dest in conn.execute(
                        "SELECT work_id,thread_id FROM v2_thread_work_tags WHERE work_id GLOB 'question:*'")}
                    for qid, origin in db.execute("""SELECT question_id,origin_thread_id FROM agent_questions
                            WHERE state='open' AND origin_thread_id IS NOT NULL"""):
                        key = moved.get(qid, origin)
                        if key != origin:
                            linked.pop(qid, None)  # History stays behind when Undo transfers the work.
                        if origin in visible_sources and key in visible_sources:
                            waiting.add(canonical.get(key, key))
                for row in db.execute(
                    f"""SELECT question_id FROM {tags.QUESTION_TABLE}
                        WHERE question_id IN (SELECT value FROM json_each(?)) AND state='open'""",
                    (json.dumps(list(linked)),),
                ):
                    waiting.update(linked[row[0]])
            waiting_known = origin_available
        except (sqlite3.Error, OSError, ValueError):
            waiting.clear()
    qualified = thread_leads.qualified_leads(conn, stream)
    for item in items:
        identity, key = item["thread_id"], item["canonical_thread_id"]
        if key in private or identity in private:
            continue
        item.update(
            last_visible_at=activity.get(key),
            filing=placements.get(identity)
            or dict(
                sequence=0,
                home_lane=None,
                linked_lanes=[],
                goal=None,
                operator_override=False,
                color_key="gray",
                mark=identity,
            ),
        )
        if key in waiting or waiting_known:
            item["waiting"] = key in waiting
        if lead := qualified.get(identity):
            item["qualified_lead"] = lead
    extras = {}
    if browsing:
        extras["view"] = "open_attention"
        from thread_direct import pending
        attention = waiting | {canonical.get(k, k) for k in unanswered(conn, stream, actor) if k not in private}
        def visible(item):
            key = item["thread_id"]
            if item["state"] == "open":
                return True
            if item["state"] == "finished" or item["merged_into"] or key in private:
                return False
            return key in attention or (key in direct and pending(conn, key))
        items = [item for item in items if visible(item)]
    return {**extras, "threads": items, "text": "\n".join(map(registry._line, items)) or "No threads."}


def filing(conn, identity):
    row = conn.execute("""SELECT sequence,actor_generation FROM v2_thread_events
        WHERE thread_id=? AND operation='filed' ORDER BY sequence DESC LIMIT 1""", (identity,)).fetchone()
    targets = tags.live_tags(conn, ("thread_event", "", str(row[0]))) if row else ()
    lanes = [key for kind, key in targets if kind == "lane"]
    hue = conn.execute("SELECT hue FROM v2_assistant_composite_lanes WHERE lane_id=?",
                       (lanes[0],)).fetchone() if lanes else None
    return {"sequence": row[0] if row else 0, "home_lane": lanes[0] if lanes else None,
            "linked_lanes": lanes[1:], "goal": next((key for kind, key in targets if kind == "goal"), None),
            "operator_override": bool(row and row[1] is None),
            "color_key": (resolve_hue(hue[0]) if hue else None) or "gray", "mark": identity}


def require_home_filing_scope(conn, ledger, identity, actor, generation, *, role):
    """Shared authority and source proof for ordinary thread metadata writes."""
    import thread_composite
    import thread_leads

    if role not in {"desk", "seat"} or not generation or not thread_leads.seat_active(conn, actor, generation):
        raise ValueError("thread_ledger_unauthorized")
    if not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity):
        raise ValueError("thread_id_invalid")
    thread_home.require_ordinary(conn, identity)
    current = registry._show(conn, ledger.composite_stream, identity)
    if current["state"] != "open" or current["canonical_thread_id"] != identity or current["merged_into"] is not None:
        raise ValueError("thread_not_open")
    if role == "seat" and (thread_leads.current_lead(conn, identity) != {"stream_id": actor, "generation": generation}
                           or not thread_leads.lead_may_read(conn, actor, generation, identity)):
        raise ValueError("thread_ledger_unauthorized")
    return thread_composite._sources(conn, ledger, identity)


LANE_NOTICE = "thread_lane"
PROMPT_STALE = "thread_prompt_stale"
# Producers whose exact unfiled lead may read lane_choices on its own contextual show.
LANE_CHOICE_SOURCES = ("plus",)


def _lane_source(source):
    """Each lane prompt producer's filing-scope options and exact owner check. Unknown sources fail closed."""
    if source == "plus":
        import thread_chat
        return {}, thread_chat.plus_lead
    return None


def lane_choices(conn, stream):
    """Only the ids and names of open lanes a lead can file into."""
    return [dict(lane_id=row[0], title=row[1]) for row in conn.execute("""SELECT lane_id,title
        FROM v2_assistant_composite_lanes WHERE stream_id=? AND work_state IN ('active','paused','blocked')
        ORDER BY lane_id""", (stream,))]


def opening_lane(conn, stream, given=None, message=None):
    """The lane a new thread starts in: the named one, the open lane its message is filed under, or the only open one."""
    open_lanes = [lane["lane_id"] for lane in lane_choices(conn, stream)]
    if given is None:
        filed = {value for kind, value in tags.live_tags(conn, message) if kind == "lane"} if message else set()
        fitting = [lane for lane in open_lanes if lane in filed] or open_lanes
        given = fitting[0] if len(fitting) == 1 else None
    if given not in open_lanes and (given is not None or open_lanes):
        raise ValueError("thread_open_lane_required: a new thread starts in an open lane")
    return given


def unfiled_lead(conn, ledger, identity, **scope):
    """The exact current lead of a never-filed thread, with the same authority as its file command."""
    import thread_leads

    lead = thread_leads.current_lead(conn, identity)
    if not lead:
        return None
    try:
        require_home_filing_scope(conn, ledger, identity, lead["stream_id"], lead["generation"], role="seat", **scope)
    except (KeyError, ValueError):
        return None
    # Any earlier filing, including an explicit clear or operator placement, is a choice.
    if filing(conn, identity)["sequence"] or _declined(conn, identity):
        return None
    return lead


def _declined(conn, identity):
    return conn.execute("""SELECT 1 FROM v2_thread_filing_state
        WHERE source='lane_declined' AND subject_id=?""", (identity,)).fetchone() is not None


def _lane_lead(conn, ledger, identity, source):
    entry = _lane_source(source)
    if entry is None:
        return None
    scope, owner = entry
    lead = unfiled_lead(conn, ledger, identity, **scope)
    return lead if lead and owner(conn, ledger, identity) == lead else None


def queue_lane_notice(conn, ledger, identity, notice_id, message, *, source, **metadata):
    """One durable private lane prompt for the unfiled lead. Returns that lead when it was queued."""
    from message_envelopes import build_notice_body
    from store_routing import _insert_outbound_notice_conn

    lead = _lane_lead(conn, ledger, identity, source)
    if not lead or conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (notice_id,)).fetchone():
        return None
    _insert_outbound_notice_conn(
        conn, notice_id=notice_id, tell_id=notice_id, dedupe_key=notice_id, kind=LANE_NOTICE,
        recipient_stream_id=lead["stream_id"], body=build_notice_body(notice_id, message),
        metadata={**metadata, "source": source, "recipient_generation": lead["generation"], "thread_id": identity})
    return lead


def lane_notice_current(conn, ledger, notice):
    """Delivery fence: the addressed generation still owns, leads and may file the still unfiled thread."""
    meta = notice["metadata"]
    meta = json.loads(meta) if isinstance(meta, str) else meta
    lead = dict(stream_id=notice["recipient_stream_id"], generation=meta.get("recipient_generation"))
    return _lane_lead(conn, ledger, meta.get("thread_id"), meta.get("source")) == lead


def check_lane_input(ledger, owner, conn, tell_id, delivery):
    """Pre-input fence: a filing or lead change committed after the claim makes the prompt stale."""
    from sessions import VerbError

    notice = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (tell_id,)).fetchone()
    meta = json.loads(notice["metadata"]) if notice else {}
    if (not notice or notice["lease_owner"] != owner or notice["delivered_at"] or notice["terminal_at"]
            or (delivery["to_stream_id"], delivery["notification_answer_generation"])
            != (notice["recipient_stream_id"], meta.get("recipient_generation"))
            or not lane_notice_current(conn, ledger, notice)):
        raise VerbError(PROMPT_STALE, PROMPT_STALE, phase="not_started")


def file_home_lane(conn, ledger, args, actor, generation, *, role):
    """The marked route authorizes only a strict, current home-lane edit."""
    registry.require_enabled(conn)
    transport = {"type", "request_id", "msg_id", "client", "from_stream_id", "stream_token",
                 "_auth_context", "_client_websocket"}
    required = {"thread_id", "filing_mode", "expected_filing", "home_lane"}
    if args.get("filing_mode") != "home_lane_v1" or set(args) - transport != required:
        raise ValueError("thread_filing_invalid")
    identity, home, expected = args["thread_id"], args["home_lane"], args["expected_filing"]
    require_home_filing_scope(conn, ledger, identity, actor, generation, role=role)
    prior = filing(conn, identity)
    if prior["operator_override"]:
        raise ValueError("thread_filing_locked")
    if prior["linked_lanes"] or prior["goal"] is not None:
        raise ValueError("thread_filing_invalid")
    if home is not None and (not isinstance(home, str) or not tags.LANE_ID.fullmatch(home) or not conn.execute(
            "SELECT 1 FROM v2_assistant_composite_lanes WHERE stream_id=? AND lane_id=?",
            (ledger.composite_stream, home)).fetchone()):
        raise ValueError("thread_filing_invalid")
    if type(expected) is not int or expected < 0 or expected != prior["sequence"]:
        raise ValueError("thread_filing_stale")
    result = prior if prior["home_lane"] == home else _record_filing(
        conn, identity, actor, generation, [home] if home is not None else [], None)
    if home is None and not prior["sequence"] and any(_lane_lead(conn, ledger, identity, source) == dict(
            stream_id=actor, generation=generation) for source in LANE_CHOICE_SOURCES):
        # Clearing a never-filed lane records no filing, but the prompted lead has answered.
        conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state(source,subject_id)
            VALUES ('lane_declined',?)""", (identity,))
    return {**result, "text": f"{identity} filed at sequence {result['sequence']}: {home or 'unassigned'}"}


def file_thread(conn, ledger, args, actor, generation, *, role):
    """The first lane on a filing event is home. Never reassign the work or copy messages."""
    registry.require_enabled(conn)
    stream = ledger.composite_stream
    identity = args.get("thread_id")
    initial_only = "register_chat" in args or not registry.evolution_writes()
    if initial_only:
        # A zero sequence can only create the first filing or replay that placement.
        if (role != "desk"
                or type(args.get("expected_filing")) is not int or args["expected_filing"] != 0
                or not args.get("home_lane") or args.get("linked_lanes", []) != []
                or args.get("goal") is not None):
            raise ValueError("thread_evolution_disabled")
        if not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity):
            raise ValueError("thread_id_invalid")
        import thread_composite
        thread_composite._sources(conn, ledger, identity)
    from thread_direct import audience
    if generation is None and audience(conn, identity) not in (None, actor):
        raise ValueError("thread_direct_unauthorized")
    current = registry._show(conn, stream, identity)
    if current["state"] != "open":
        raise ValueError("thread_not_open")
    home, linked, goal = args.get("home_lane"), args.get("linked_lanes", []), args.get("goal")
    if not isinstance(linked, list) or (home is None and (linked or goal is not None)):
        raise ValueError("thread_filing_invalid")
    lanes = [] if home is None else [home, *linked]
    if any(not isinstance(lane, str) or not tags.LANE_ID.fullmatch(lane) or not conn.execute(
            "SELECT 1 FROM v2_assistant_composite_lanes WHERE stream_id=? AND lane_id=?",
            (stream, lane)).fetchone() for lane in lanes) or len(set(lanes)) != len(lanes):
        raise ValueError("thread_filing_invalid")
    if goal is not None:
        goals = tags._state_conn(conn).get("goal_observations", {})
        record = goals.get(goal) if isinstance(goal, str) else None
        if not record or (record.get("facts") or {}).get("lane_id") not in lanes:
            raise ValueError("thread_filing_invalid")
    prior = filing(conn, identity)
    if prior["operator_override"] and generation is not None:
        raise ValueError("thread_filing_locked")
    if initial_only and prior["sequence"] and conn.execute(
            """SELECT 1 FROM v2_thread_events
               WHERE thread_id=? AND operation='filed' AND sequence<? LIMIT 1""",
            (identity, prior["sequence"])).fetchone():
        raise ValueError("thread_filing_stale")
    if "register_chat" in args:
        # Filing and registration commit together, including an exact retry of a prior placement.
        import thread_chat
        thread_chat.register_existing(conn, current, args["register_chat"])
    if (home, linked, goal, generation is None) == (
            prior["home_lane"], prior["linked_lanes"], prior["goal"], prior["operator_override"]):
        return prior
    expected = args.get("expected_filing")
    if type(expected) is not int or expected != prior["sequence"]:
        raise ValueError("thread_filing_stale")
    return _record_filing(conn, identity, actor, generation, lanes, goal)


def _record_filing(conn, identity, actor, generation, lanes, goal):
    event = conn.execute("""INSERT INTO v2_thread_events(thread_id,operation,actor,actor_generation,created_at)
        VALUES (?,'filed',?,?,?)""", (identity, actor, generation, tags.timestamp()))
    entry = registry.resolve(conn, event.lastrowid)
    tags.ensure_entry(conn, entry)
    targets = [("lane", lane) for lane in lanes]
    if goal is not None:
        targets.append(("goal", goal))
    tags.add_tags(conn, entry, targets, origin="thread.file", actor=actor, generation=generation)
    return filing(conn, identity)


def _registered_operator(ledger, principal):
    if not isinstance(principal, str) or not principal.startswith("operator:"):
        return False
    try:
        record = ledger.server.operator_credential_registry.load().credentials.get(principal.removeprefix("operator:"))
    except (OSError, ValueError):
        return False
    return bool(record and not record.get("scope") and not record.get("revoked_at"))


def _registered_route_operator(ledger, route):
    from _shared.advisor_rule import OPERATOR_ORIGIN

    return (route and route["operator_origin"] == OPERATOR_ORIGIN
            and _registered_operator(ledger, route["actor_stream_id"]))


def require_told_here(conn, ledger, reference, actor, thread_id):
    """Only a verified message of the operator in this very thread, and only their last word on it. A word in another
    thread closes nothing here, and neither does one that they or the desk have taken back since."""
    import thread_status

    entry = tags.resolve(conn, "direct_message", reference)
    subjects = [("operator_message", stream, reference) for stream in (ledger.composite_stream, *(
        "thread:" + source for source in registry.thread_source_ids(conn, thread_id)))]
    if entry and entry.author == "operator":
        subjects.append(entry.subject)
    denied = "thread_cleanup_unauthorized"
    if _operator_reference(conn, ledger, reference, actor, thread_id=thread_id):
        for subject in subjects:
            if thread_status.resolve_source(conn, ledger, thread_id, actor, subject):
                if (why := _overtaken(conn, thread_id, subject)) is None:
                    return
                denied = f"thread_cleanup_unauthorized: {why}"
    raise ValueError(denied)


#: What the agent reads when the message that it names is not, or not for certain, the operator's last word.
FRESH = "Ask the operator again and name the new message."
BEFORE = "That message is from before the last update of the service, so nobody can tell which word came last. " + FRESH
AFTER = "Something was said or decided about this thread after that message, or may have been. " + FRESH


def _overtaken(conn, thread_id, subject):
    """None if nothing the operator wrote here and no word against finishing came after this message, in the order the
    service received them, or else what the agent reads. A message without a receipt has no place in that order, so its
    own second already counts as later."""
    from thread_native import chat_input

    sources = registry.thread_source_ids(conn, thread_id)
    # The apps give a message of the main chat an ID of its own. Its receipt stands under the request that brought it.
    sent = f"SELECT input_request_id FROM {tags.ROUTE_TABLE} WHERE stream_id={{}} AND input_identity={{}}"
    route = conn.execute(sent.format("?", "?"), subject[1:]).fetchone()
    receipt = tags.receipt_rows(conn, route[0] if route else subject[2], subject[1]).fetchone()
    if not receipt:
        return AFTER
    if receipt["receipt_rowid"] <= registry.lifecycle.spoken_against(conn, []):
        return BEFORE
    if receipt["receipt_rowid"] <= registry.lifecycle.spoken_against(conn, sources):
        return AFTER
    if any(place > receipt["receipt_rowid"] for _, _, place, _ in chat_input(conn, sources)):
        return AFTER
    return AFTER if conn.execute(f"""SELECT 1 FROM v2_thread_tags t LEFT JOIN v2_thread_entries e USING(subject_kind,subject_stream,subject_id)
        WHERE t.target_kind='thread' AND t.target_id IN (SELECT value FROM json_each(:sources)) AND t.retired_at IS NULL
        AND t.subject_kind IN ('operator_message','direct_message') AND coalesce(e.author,'operator')='operator'
        AND (t.subject_stream,t.subject_id)<>(:stream,:key)
        AND coalesce((SELECT min(r.rowid) FROM {tags.RECEIPT_TABLE} r WHERE r.to_stream_id=t.subject_stream
                      AND r.request_id=coalesce(({sent.format("t.subject_stream", "t.subject_id")}),t.subject_id))>:place, {tags.second('e.happened_at')}>={tags.second(':at')}, 1) LIMIT 1""",
        dict(sources=json.dumps(sources), stream=subject[1], key=subject[2], place=receipt["receipt_rowid"],
             at=receipt["created_at"])).fetchone() else None


def _operator_reference(conn, ledger, reference, actor, *, thread_id=None, registered=False):
    """The caller supplies an ID, never the message, author or its ownership."""
    import assistant_owed
    import thread_public_append

    stream = ledger.composite_stream
    if assistant_owed.operator_route(conn, stream, reference):
        return not registered or _registered_route_operator(ledger, assistant_owed.route(conn, stream, reference))
    if thread_id is not None:
        import thread_composite
        import thread_status

        subject = ("operator_message", "thread:" + thread_id, reference)
        try:
            if thread_status.resolve_source(conn, ledger, thread_id, actor, subject):
                route = thread_composite.route(conn, reference)
                source = thread_composite.ThreadSource(ledger, thread_id, reference)
                if (route and route["stream_id"] == source.stream and route["input_identity"] == reference
                        and thread_composite._admission_proven(conn, route, source)):
                    return not registered or _registered_route_operator(ledger, route)
        except thread_status.SOURCE_ERRORS:
            pass
    entry = tags.resolve(conn, "direct_message", reference)
    if not entry or entry.author != "operator" or not entry.pointer.get("receipt_rowid"):
        return False
    owners = [key for kind, key in tags.live_tags(conn, entry.subject) if kind == "thread"]
    if len(owners) != 1:
        return False
    origin, = owners
    row = conn.execute(registry.CURRENT + " AND t.thread_id=? AND " + thread_home.VISIBLE_THREAD,
                       (stream, origin)).fetchone()
    if not row or row["state"] != "open":
        return False
    thread_public_append.desk_cleanup_sources(conn, ledger, origin)
    if registered:
        receipts = tags.receipt_rows(conn, entry.subject[2], entry.subject[1]).fetchall()
        receipt = next((r for r in receipts if r["receipt_rowid"] == entry.pointer["receipt_rowid"]), None)
        if not receipt or not tags.direct_receipt(receipt) or not receipt["submission_confirmed"]:
            return False
        metadata = json.loads(receipt["meta_json"])
        proof = metadata.get("_input_proof") if isinstance(metadata, dict) else None
        return (isinstance(proof, dict) and proof.get("sender_kind") == "operator"
                and proof.get("sender_verified") is True and _registered_operator(ledger, receipt["actor_stream_id"]))
    return True


def desk_cleanup(conn, ledger, action, args, role, actor, generation):
    """Authorize just the current desk, in the same transaction as the state event."""
    import thread_public_append
    import thread_record

    if role != "desk" or action not in lifecycle.LEGACY:
        raise ValueError("thread_evolution_disabled")
    allowed = thread_record.ENVELOPE | {"expected_revision", "reason", "ruling_message_id"}
    if action == "thread.reopen":
        allowed |= {"lead", "home_lane"}
    if action == "thread.park":
        allowed.add("due_at")
        if not args.get("due_at"):
            raise ValueError("thread_return_required")
    stream, identity = ledger.composite_stream, args.get("thread_id")
    reference = args["ruling_message_id"]
    if (set(args) - allowed or not isinstance(reference, str) or not reference.strip()
            or not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity)
            # A finished thread cannot be filed any more, so a lane is no condition for bringing it back.
            or action != "thread.reopen" and not filing(conn, identity)["home_lane"]):
        raise ValueError("thread_cleanup_unauthorized")
    sources = thread_public_append.desk_cleanup_sources(conn, ledger, identity)
    # The first transition can close the ruling's own thread. Only a stored
    # match for this actor, generation and exact request can reuse its proof.
    if not lifecycle.replay(conn, identity, action, args, actor, generation):
        ruling_thread = identity if action in {"thread.finish", "thread.park"} else None
        if not _operator_reference(conn, ledger, reference, actor, thread_id=ruling_thread):
            raise ValueError("thread_cleanup_unauthorized")
    return open_owed(conn, stream, sources)


def open_owed(conn, stream, sources):
    # Publication-only promises have no input IDs. Preserve both forms in
    # place and return identifiers only, never private labels or content.
    return [row[0] for row in conn.execute("""
        SELECT DISTINCT o.owed_id FROM v2_assistant_owed o JOIN v2_thread_tags t
        ON t.subject_stream=o.stream_id AND t.target_kind='thread' AND t.retired_at IS NULL
        AND t.target_id IN (SELECT value FROM json_each(?))
        WHERE o.stream_id=? AND o.state='open'
          AND ((t.subject_kind='operator_message' AND t.subject_id IN (SELECT value FROM json_each(o.source_ids)))
            OR (t.subject_kind='publication' AND (t.subject_id=o.opened_by
                OR (o.source_kind='publication' AND t.subject_id=o.source_id))))
        ORDER BY o.owed_id""", (json.dumps(sources), stream))]


def initialize(conn):
    # Link to the tag episode, so a later correction cannot revive old context.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_question_context (
        tag_id INTEGER PRIMARY KEY REFERENCES v2_thread_tags(id),
        input_id TEXT NOT NULL, prior_question_id TEXT, change_id TEXT, input_stream TEXT)""")
    if not any(row["name"] == "input_stream" for row in conn.execute(
            "PRAGMA table_info(v2_thread_question_context)")):
        conn.execute("ALTER TABLE v2_thread_question_context ADD COLUMN input_stream TEXT")


def link_context(conn, episode, context, stream, path, *, actor):
    """Link a question to an input in its source history."""
    from thread_direct import audience, membership, reserved_name
    from thread_filing import private_question_input

    invalid = ValueError("thread_question_context_invalid")
    if (episode["subject_kind"] != "question" or episode["target_kind"] != "thread"
            or not isinstance(context, dict) or not context.get("input_id")
            or context.keys() - {"input_id", "prior_question_id", "change_id"}
            or any(not isinstance(value, str) or not value for value in context.values())):
        raise invalid

    sources = registry.thread_source_ids(conn, episode["target_id"])
    targets = {("thread", source) for source in sources}
    owner = audience(conn, sources[0])
    existing = conn.execute("""SELECT tag_id,input_id,prior_question_id,change_id,input_stream
        FROM v2_thread_question_context WHERE tag_id=?""", (episode["id"],)).fetchone()
    with tags.open_questions(path) as db:
        question = tags.question_row(db, episode["subject_id"])
        if question is None:
            raise invalid
        producer = question["producer_stream_id"]
        private = reserved_name(producer)
        if private != (owner is not None):
            raise invalid
        if private:
            origin = membership(conn, producer)
            if origin not in sources or audience(conn, origin) != owner or actor != owner:
                raise invalid
        if (prior_id := context.get("prior_question_id")) is not None:
            prior = tags.question_row(db, prior_id)
            if prior_id == episode["subject_id"] or not tags.answer_entry(prior):
                raise invalid
            prior_producer = prior["producer_stream_id"]
            if (private and membership(conn, prior_producer) not in sources
                    or not private and reserved_name(prior_producer)
                    or not targets.intersection(tags.live_tags(conn, ("question", "", prior_id)))):
                raise invalid

    values = (episode["id"], context["input_id"], context.get("prior_question_id"), context.get("change_id"),
              producer if private else None)
    if existing:
        if tuple(existing) != values:
            raise ValueError("thread_question_context_conflict")
        return
    for key in ("input_id", "change_id"):
        if (value := context.get(key)) is None:
            continue
        if private:
            if not private_question_input(conn, question, value, owner, origin):
                raise invalid
        elif not targets.intersection(tags.live_tags(conn, ("operator_message", stream, value))):
            raise invalid
    conn.execute("""INSERT INTO v2_thread_question_context
        (tag_id,input_id,prior_question_id,change_id,input_stream) VALUES (?,?,?,?,?)""", values)


def question_context(conn, identity, path=None):
    """Aggregate the active question links for an already-authorized thread view."""
    sources = registry.thread_source_ids(conn, identity)
    questions, linked = {}, {}
    rows = conn.execute("""SELECT t.subject_id,c.input_id,c.prior_question_id,c.change_id,c.input_stream
        FROM v2_thread_tags t LEFT JOIN v2_thread_question_context c ON c.tag_id=t.id
        WHERE t.target_kind='thread' AND t.target_id IN (SELECT value FROM json_each(?))
        AND t.subject_kind='question' AND t.retired_at IS NULL
        ORDER BY (t.target_id<>?),t.id""", (json.dumps(sources), sources[0]))
    for row in rows:
        linked[row["subject_id"]] = None
        if row["input_id"] is None or row["subject_id"] in questions:
            continue
        context = {key: row[key] for key in ("input_id", "prior_question_id", "change_id") if row[key] is not None}
        if row["input_stream"] is not None:
            context["input_ref"] = {"kind": "direct_message", "stream_id": row["input_stream"],
                                    "input_id": row["input_id"]}
        questions[row["subject_id"]] = context

    waiting = []
    # Undo can assign a question here while its history remains in another thread.
    from thread_work import assignments
    moved = assignments(conn, sources, "question") if path is not None else {}
    for (_, work), owner in moved.items():
        if owner in sources:
            linked[work.removeprefix("question:")] = None
    if linked and path is not None:
        with tags.open_questions(path) as db:
            for key in linked:
                row = tags.question_row(db, key)
                if row and row["state"] == "open":
                    origin = row["origin_thread_id"] if "origin_thread_id" in row.keys() else None
                    owner = moved.get((origin, "question:" + key))
                    if owner is None or owner in sources:
                        waiting.append(key)
    return {"source_ids": sources, "questions": questions, "waiting": waiting}


def waiting(conn, identity, path):
    return question_context(conn, identity, path)["waiting"]


def review(conn, ledger, actor):
    """Suggest candidates only. A final reply is evidence for review, never authority to close."""
    registry.require_enabled(conn)
    from thread_direct import audience, _show
    stream, questions_path = ledger.composite_stream, ledger.questions_path
    titles, settled, overdue = {}, [], []
    pending = unanswered(conn, stream, actor)
    now = ledger.composite.owed.stamp()
    promises = {}
    for row in conn.execute("""SELECT owed_id,source_ids,due_at FROM v2_assistant_owed
            WHERE stream_id=? AND state='open' AND owed_id NOT IN (SELECT owed_id FROM v2_promise_threads) ORDER BY due_at,owed_id""", (stream,)):
        for source in json.loads(row["source_ids"]):
            promises.setdefault(source, []).append((row["owed_id"], row["due_at"]))
    for thread in conn.execute(registry.CURRENT + " AND " + thread_home.VISIBLE_THREAD + " ORDER BY t.thread_id", (stream,)):
        identity = thread["thread_id"]
        from thread_promises import view
        tracked = view(conn, stream, identity, ledger.composite.owed.stamp())
        if thread["state"] != "open":
            overdue.extend(dict(thread_id=identity, owed_id=p["owed_id"], due_at=p["due_at"])
                           for p in tracked if p["overdue"])
            continue
        owner = audience(conn, identity)
        if owner and owner != actor:
            continue
        private = _show(conn, ledger, identity, actor) if owner else None
        # Never group on the opaque shared label or across audiences.
        title = private["title"] if private else thread["title"]
        if not private or (private["turns"] and (private["turns"][0]["input"] or {}).get("confirmed")):
            titles.setdefault((owner, " ".join(title.casefold().split())), []).append(identity)
        sources = registry.thread_source_ids(conn, identity)
        inputs = [r[0] for r in conn.execute(f"""SELECT DISTINCT e.subject_id FROM v2_thread_tags e
            WHERE target_kind='thread' AND target_id IN (SELECT value FROM json_each(?))
            AND subject_kind='operator_message' AND subject_stream=? AND retired_at IS NULL
            AND {thread_home.VISIBLE_SUBJECT} ORDER BY id""",
            (json.dumps(sources), stream))]
        outstanding = {item for source in inputs for item in promises.get(source, ())}
        outstanding.update((p["owed_id"], p["due_at"]) for p in tracked)
        due = sorted(item for item in outstanding if item[1] and item[1] <= now)
        overdue.extend(dict(thread_id=identity, owed_id=key, due_at=date) for key, date in due)
        if private and (private["pending"] or any(q["state"] == "open" for q in private["questions"])):
            continue
        has_work = inputs or private or conn.execute(f"""SELECT 1 FROM v2_thread_tags t
            JOIN v2_thread_entries e USING(subject_stream,subject_kind,subject_id)
            WHERE t.target_kind='thread' AND t.target_id IN (SELECT value FROM json_each(?))
            AND t.retired_at IS NULL AND {VISIBLE_SOURCE} AND {thread_home.VISIBLE_SUBJECT}
            AND (e.subject_kind='direct_message' OR
                (e.subject_kind='operator_message' AND e.subject_stream GLOB 'thread:*')) LIMIT 1""",
            (json.dumps(sources), actor)).fetchone()
        if (has_work and not outstanding and pending.isdisjoint(sources)
                and not waiting(conn, identity, questions_path)):
            item = {"thread_id": identity, "answered": inputs}
            if private:
                item["direct_replies"] = [turn["reply"]["event_id"] for turn in private["turns"]]
            settled.append(item)
    return {"duplicates": [group for group in titles.values() if len(group) > 1],
            "settled": settled, "overdue": overdue,
            "due_returns": [item for item in lifecycle.due_returns(conn, stream, now)
                            if audience(conn, item["thread_id"]) in (None, actor)]}
