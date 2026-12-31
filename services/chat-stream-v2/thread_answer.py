"""Prove thread authority and publish through the composite reply writer."""

import json
import shlex

import store_routing as routing
from message_summaries import work_request
import thread_reply_duty as duty

import thread_composite as composite
import thread_direct
import thread_duties
import thread_home_route
import thread_lead_publish as publish
import thread_leads
import thread_lifecycle
import thread_record as record
import thread_registry as registry
import thread_replace
import thread_status
import thread_tags as tags
import thread_work
import thread_work_notice

READ = "thread.read.v2"
ANSWER = "thread.answer.v2"
STOP = "thread_work_security_refused"


def _source(conn, ledger, identity, key):
    assigned, _ = thread_work.owner(conn, identity, "request:" + key)
    source = composite.ThreadSource(ledger, identity, key)
    source.require_sources(conn)
    if assigned != identity:
        composite._sources(conn, ledger, assigned)
    saved = record.lookup(conn, key)
    if (not saved or saved["stream_id"] != source.stream or saved["dispatch_id"] != source.route_id
            or saved["input_request_id"] != key or saved["input_identity"] != key):
        raise ValueError("thread_request_not_found")
    return source, saved, assigned


def _may_work(conn, writer, identity, stream, key):
    """While a thread changes its agent, only the old one works, and only on what it already had."""
    if thread_replace.barred(conn, *writer.values()):
        raise ValueError("thread_lead_unverified")
    thread_replace.guard_input(conn, registry.canonical_thread_id(conn, identity), stream, key)


def _standing(conn, ledger, writer, identity, key=None, *, settling=False):
    """The assignment this writer works under, or None.

    What passed to the desk at a finish stays with it. Otherwise the lead works, or the desk while nobody leads."""
    assignment = thread_leads.current_assignment(conn, identity, key, settling=settling)
    assigned, changed = thread_work.owner(conn, identity, "request:" + key) if key else (identity, 0)
    thread, joined = registry.thread_membership(conn, assigned)
    if key and any(thread_duties.taken(conn, ledger.composite_stream, source, "operator_message", key)
                   for source in {identity, thread}):
        allowed = thread_duties.desk(conn, ledger) == writer
    elif assignment and all(assignment[name] == value for name, value in writer.items()):
        return assignment if thread_leads.may_act(conn, **writer) else None
    else:
        allowed = thread_status.desk_stands_in(conn, ledger, thread, *writer.values())
    if not allowed:
        return None
    thread_status._authorize_read_scope(conn, thread)
    last = conn.execute(f"""SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?
        AND operation IN ('lead_set','lead_cleared',{thread_lifecycle.STATE_EVENTS})""", (thread,)).fetchone()[0]
    return dict(writer, assignment_sequence=max(changed, joined, last))


def _request(conn, ledger, args, auth, *, final=False):
    writer = publish.writer(auth)
    fields = ("dispatch_id", "state", "message", "stay_active_reason", "reply_set") if final else ("limit", "after_key")
    identity, request = record._fields(args, "original_request_id", "assignment_sequence", *fields)
    key = thread_direct._key(args.get("original_request_id"))
    sequence = args.get("assignment_sequence")
    if request == key or type(sequence) is not int or not 0 < sequence <= record.SAFE_INTEGER:
        raise ValueError("thread_request_invalid")
    registry.require_enabled(conn)
    assignment = _standing(conn, ledger, writer, identity, key, settling=final)
    if assignment != dict(writer, assignment_sequence=sequence):
        raise ValueError("thread_lead_unverified")
    source, saved, assigned = _source(conn, ledger, identity, key)
    _may_work(conn, writer, assigned, source.stream, key)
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
    from thread_ledger import lead_view, timeline_key

    source, saved, assignment, result, assigned = _request(conn, ledger, args, auth)
    limit = args.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("thread_limit_invalid")
    if not composite._admission_proven(conn, saved, source):
        raise ValueError("thread_ledger_source_unavailable")
    rows, _ = lead_view(conn, ledger, assigned, assignment["stream_id"], auth, limit=limit, after_key=args.get("after_key"),
                        lead=(assignment["stream_id"], assignment["generation"]), byte_budget=WS_MAX_SIZE)
    import home_profiles
    if name := home_profiles.source_sender(conn, saved):
        result = dict(result, home_sender=name)
    return dict(result, state="saved", input=saved["body"], entries=rows,
                pending_replies=f"agent-orch thread-ledger thread pending-replies {assigned} --json",
                **record.media(conn, saved), **work_request(conn, ledger.composite_stream, saved),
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


PENDING = "thread.pending-replies"
PAGE = 100


def initialize(conn):
    import thread_native
    thread_native.initialize(conn)
    # Immutable selector preimages. These record neither duty nor settlement.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_reply_sets (
        digest TEXT PRIMARY KEY, snapshot TEXT NOT NULL)""")


def _position(conn, stream, key):
    return conn.execute(f"SELECT rowid FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?", (stream, key)).fetchone()[0]


def _revision(conn, route):
    subject = ("operator_message", route["stream_id"], route["input_identity"])
    return [route["dispatch_id"], route["event_id"], route["actor_stream_id"], conn.execute(
        f"SELECT MAX(id) FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}", subject).fetchone()[0]]


def freeze(conn, kind, thread, assignment, stream, revisions, labels):
    members = sorted(revisions)
    snapshot = json.dumps(dict(kind=kind, thread=thread, stream=stream, assignment=assignment,
                               revisions=revisions, labels=sorted(labels)), sort_keys=True, separators=(",", ":"))
    digest = routing._reply_set_digest(snapshot, assignment["assignment_sequence"], labels, members)
    conn.execute("INSERT OR IGNORE INTO v2_thread_reply_sets VALUES (?,?)", (digest, snapshot))
    return dict(kind=kind, thread_id=thread, members=members, digest=digest,
                assignment_sequence=assignment["assignment_sequence"])


def select(conn, args, kind, anchor):
    if "reply_set" not in args and kind != "native":
        return [anchor], None
    digest = args.get("reply_set")
    row = isinstance(digest, str) and conn.execute(
        "SELECT snapshot FROM v2_thread_reply_sets WHERE digest=?", (digest,)).fetchone()
    if not row or (snapshot := json.loads(row[0]))["kind"] != kind:
        raise ValueError("thread_reply_set_unknown")
    members = sorted(snapshot["revisions"])
    expected = routing._reply_set_digest(row[0], snapshot["assignment"]["assignment_sequence"],
                                         snapshot["labels"], members)
    group = dict(members=members, splittable=kind == "native", digest=expected)
    return sorted(routing.select_reply_members(group, anchor, args)), snapshot


def _require_reply_mode(conn, ledger):
    stream = ledger.composite_stream
    if (tags.setting(conn, tags.LEAD_PUBLISH_MODE) != "reply"
            or not ledger.store._strict_publication_state_conn(conn, stream)["enabled"]):
        raise ValueError("thread_lead_publish_off")


def _delegated(conn, ledger, writer, message_id):
    stream = ledger.composite_stream
    decision = conn.execute("""SELECT thread_id FROM v2_thread_lead_deliveries
        WHERE stream_id=? AND message_id=? AND duty='lead'""", (stream, message_id)).fetchone()
    if not decision:
        raise ValueError("thread_reply_not_delegated")
    thread = decision[0]
    if not thread_leads.lead_may_read(conn, writer["stream_id"], writer["generation"], thread):
        raise ValueError("thread_lead_unverified")
    if back := duty.returned(conn, stream, message_id):
        raise ValueError("thread_reply_returned: " + back["reason"])
    route = conn.execute(f"""SELECT * FROM {tags.ROUTE_TABLE}
        WHERE stream_id=? AND input_identity=? AND delivery_state='landed'""", (stream, message_id)).fetchone()
    if not route:
        raise ValueError("thread_reply_route_failed")
    targets = tags.live_tags(conn, ("operator_message", stream, message_id))
    if not duty.selects(conn, stream, message_id, thread):
        raise ValueError("thread_reply_retagged")
    _may_work(conn, writer, thread, stream, message_id)
    return route, thread, targets


def _cursor(value):
    """Saved event and delegated route positions; None marks a finished source."""
    if value is None:
        return 0, 0
    if (not isinstance(value, list) or len(value) != 2 or value == [None, None] or not all(
            v is None or type(v) is int and 0 <= v <= record.SAFE_INTEGER for v in value)):
        raise ValueError("thread_cursor_invalid")
    return value


def pending(conn, ledger, args, auth):
    registry.require_enabled(conn)
    writer = publish.writer(auth)
    thread = composite._identity(args)
    saved_after, delegated_after = _cursor(args.get("cursor"))
    assignment = _standing(conn, ledger, writer, thread, settling=True)
    desk = thread_duties.desk(conn, ledger) == writer
    if (not assignment and not (desk and thread_duties.rows(conn, ledger.composite_stream, thread))
            or thread_replace.barred(conn, *writer.values())):
        raise ValueError("thread_lead_unverified")
    # The desk has its own list for the main chat and no chat of its own here.
    leads = assignment and assignment == thread_leads.current_assignment(conn, thread, settling=True)
    limit = thread_replace.input_limit(conn, registry.canonical_thread_id(conn, thread))
    groups = {}

    def add(kind, origin, binding, route, targets):
        labels = tuple(sorted(tags.tag_text(t) for t in targets))
        group = (kind, origin, binding["assignment_sequence"], route["stream_id"], route["actor_stream_id"], labels)
        groups.setdefault(group, {})[route["input_identity"]] = _revision(conn, route)

    # Each page scans at most PAGE rows per source kind. Positions advance past
    # rows another owner holds, so later pages neither skip nor repeat inputs.
    sources = registry.thread_source_ids(conn, thread)
    rows = [] if saved_after is None else record.pending_rows(conn, sources, saved_after, PAGE, skip_stop=True)
    for row in rows:
        origin = row["stream_id"][7:]
        key = row["input_request_id"]
        binding = _standing(conn, ledger, writer, origin, key, settling=True)
        if not binding:
            continue
        source, route, assigned = _source(conn, ledger, origin, key)
        if limit is not None and _position(conn, source.stream, key) > limit:
            continue
        if composite._admission_proven(conn, route, source):
            add("saved", origin, binding, route, tags.live_tags(conn, ("operator_message", source.stream, key)))
    stream = ledger.composite_stream
    held = [] if delegated_after is None or not leads else conn.execute(f"""SELECT d.message_id,r.rowid
        {duty.open_inputs()} AND {duty.HELD} AND d.thread_id=? AND r.rowid>?
        ORDER BY r.rowid LIMIT ?""", (stream, thread, delegated_after, PAGE)).fetchall()
    if held:
        _require_reply_mode(conn, ledger)
    for row in held:
        if limit is not None and row[1] > limit:
            continue
        route, origin, targets = _delegated(conn, ledger, writer, row[0])
        add("delegated", origin, assignment, route, targets)
    sets = [freeze(conn, kind, origin, dict(writer, assignment_sequence=seq), stream, revisions, labels)
            for (kind, origin, seq, stream, actor, labels), revisions in groups.items()]
    after = [rows[-1]["event_id"] if len(rows) == PAGE else None, held[-1][1] if len(held) == PAGE else None]
    result = dict(thread_id=thread, reply_sets=sets, next_cursor=None if after == [None, None] else after)
    if args.get("cursor") is None and (direct := _direct_messages(
            conn, ledger, writer, registry.canonical_thread_id(conn, thread))):
        result["direct_messages"] = direct
    if leads and args.get("cursor") is None:
        import thread_native
        import thread_reconciliation
        group = thread_native.pending(conn, thread, writer)
        if group:
            sets.append(group)
        if thread_reconciliation.needs_native_review(conn, ledger, thread, writer, group["members"] if group else ()):
            result["native_review_required"] = True
    return result


def _answers_direct(conn, ledger, writer, thread, chat, key):
    """Whoever holds the thread answers for an agent that no longer does. What passed to the desk at a finish stays with it."""
    if any(thread_duties.taken(conn, ledger.composite_stream, source, "direct_message", key, chat)
           for source in registry.thread_source_ids(conn, thread)):
        return thread_duties.desk(conn, ledger) == writer
    return _standing(conn, ledger, writer, thread) is not None


def _own(proof, writer):
    """A message to the chat of the writer's own run is answered there."""
    return proof is not None and all(proof[0][name] == value for name, value in writer.items())


def _direct_messages(conn, ledger, writer, thread):
    """Open messages in chats of agents that no longer lead, each with its command if an answer can settle it."""
    import thread_native

    thread_native.credit(conn, thread)  # An answer that is already there settles its message first.
    found = []
    for subject, row in thread_native._open_inputs(conn, thread).items():
        _, chat, key = subject
        proof = thread_native.provable(conn, subject, row)
        if _own(proof, writer) or not _answers_direct(conn, ledger, writer, thread, chat, key):
            continue
        entry = conn.execute(f"SELECT happened_at,opening_words FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}",
                             subject).fetchone()
        item = dict(original_request_id=key, stream=chat, **(dict(entry) if entry else {}))
        if proof:
            item["command"] = shlex.join(["agent-orch", "thread-ledger", "thread", "answer", thread, key,
                                          "--stream", chat, "--message", "TEXT"])
        found.append(item)
    return found


def _answer_direct(conn, ledger, args, auth):
    """Answer a message to the chat of an agent that no longer leads, in the record of the thread.

    The answer settles exactly this message. The chat stays as it is, and so does the thread."""
    import thread_native

    writer = publish.writer(auth)
    identity, request = record._fields(args, "original_request_id", "stream", "state", "message")
    key, chat = thread_direct._key(args.get("original_request_id")), args.get("stream")
    message = record.text(args.get("message"))
    if request == key or args.get("state") != "final" or not isinstance(chat, str) or not chat:
        raise ValueError("thread_reply_invalid")
    registry.require_enabled(conn)
    effective = registry.canonical_thread_id(conn, identity)
    if not _answers_direct(conn, ledger, writer, effective, chat, key):
        raise ValueError("thread_lead_unverified")
    thread_status._authorize_read_scope(conn, effective)
    subject = ("direct_message", chat, key)
    thread_native.credit(conn, effective)
    if _own(thread_native.provable(conn, subject, thread_native._open_inputs(conn, effective).get(subject)), writer):
        raise ValueError("thread_reply_invalid")
    source = composite.ThreadSource(ledger, effective, key)
    thread = conn.execute(registry.CURRENT + " AND t.thread_id=?", (ledger.composite_stream, effective)).fetchone()
    try:
        stored = publish.record(conn, stream=source.stream, thread=thread, writer=writer, message=message,
                                key="thread-answer-direct:" + json.dumps([chat, key], separators=(",", ":")), destination=source)
    except ValueError as exc:
        if str(exc) == "assistant_publication_idempotency_conflict":
            raise ValueError("thread_reply_conflict") from exc
        raise
    if not stored["duplicate"]:
        credited, unanswered = thread_native.credit(conn, effective, final=stored["event_id"], members={subject})
        if subject not in credited:
            # Without its proof the answer would settle nothing. The caller's transaction takes it back.
            raise ValueError("thread_ledger_source_unavailable" if subject in unanswered else "thread_request_settled")
        tags.apply_tag(conn, tags.publication_entry(conn, stored, event=stored["event"]), ("thread", effective), "add",
                       origin="publish", actor=writer["stream_id"], generation=writer["generation"], preserve_source=True)
    return dict(thread_id=identity, request_id=request, original_request_id=key, stream=chat, state="answered",
                **publish.receipt(stored))


def last_words(conn, ledger, identity, writer, key, message, members):
    """The last answer of a lead that closes its thread, in the record of the thread.

    It settles the messages it names, as far as they are proven, and nothing else. The rest passes to the desk
    before anything can wait, so neither a later end of the turn nor a repeat of the finish can answer it."""
    import thread_native

    record.text(message)
    prior = conn.execute(f"SELECT * FROM {tags.PUBLICATION_TABLE} WHERE publication_key=?", (key,)).fetchone()
    if prior:
        if json.loads(prior["canonical_payload_json"])["message"] != message:
            raise ValueError("thread_request_conflict")
        return prior["event_id"], None
    source = composite.ThreadSource(ledger, identity, key)
    routes, labels, revisions, held = {}, set(), {}, None
    for kind, stream, member in members:
        if kind != "operator_message" or stream != source.stream:
            continue
        assignment = _standing(conn, ledger, writer, identity, member, settling=True)
        named, route, _ = _source(conn, ledger, identity, member)
        if (assignment and route["answered_by_event_id"] is None and route["error_code"] is None
                and composite._admission_proven(conn, route, named)):
            routes[member], held = route, assignment
            revisions[member] = _revision(conn, route)
            labels |= {tags.tag_text(t) for t in tags.live_tags(conn, (kind, stream, member))}
    linked = {}
    if routes:
        anchor = max(routes, key=lambda member: routes[member]["event_id"])
        linked = dict(dispatch_id=routes[anchor]["dispatch_id"], message_id=anchor, state="final", members=list(routes.values()))
        if len(routes) > 1:
            linked["selector"] = freeze(conn, "saved", identity, held, source.stream, revisions, labels)["digest"]
    thread = conn.execute(registry.CURRENT + " AND t.thread_id=?", (ledger.composite_stream, identity)).fetchone()
    # A thread with its agent's Chat shows that Chat, so the words go there like every other post of the lead.
    # An answer to messages of the thread's own record stays beside them.
    place = publish.design_destination(conn, source.composite, identity)
    if routes or place.stream == source.stream:
        place = source
    stored = publish.record(conn, stream=place.stream, thread=thread, writer=writer, key=key, message=message,
                            destination=place, **linked)
    tags.apply_tag(conn, tags.publication_entry(conn, stored, event=stored["event"]), ("thread", identity), "add",
                   origin="publish", actor=writer["stream_id"], generation=writer["generation"], preserve_source=True)
    thread_native.credit(conn, identity, final=stored["event_id"],
                         members={(kind, chat, member) for kind, chat, member in members if kind == "direct_message"
                                  and _answers_direct(conn, ledger, writer, identity, chat, member)})
    if ledger.composite.enabled:
        thread_duties.take_messages(conn, ledger, identity, thread["title"])
    return stored["event_id"], stored


def answer(conn, ledger, args, auth, *, delegated=False):
    if not delegated and args.get("state") == "dropped":
        return _drop(conn, ledger, args, auth)
    if not delegated and "stream" in args:
        return _answer_direct(conn, ledger, args, auth)
    registry.require_enabled(conn)
    writer = publish.writer(auth)
    state = args.get("state")
    reason = source = classified = None
    if delegated:
        fields = publish.data_fields(args)
        if args.get("next_final") is True:
            import thread_native
            return thread_native.declare(conn, ledger, fields, writer)
        if state == "returned":
            if extra := fields.keys() - {"message_id", "state", "reason"}:
                raise ValueError("thread_reply_invalid: " + min(extra))
            return thread_home_route.hand_back(conn, ledger, writer, fields.get("message_id"), fields.get("reason"))
        _require_reply_mode(conn, ledger)
        for name in ("message_id", "state", "message"):
            if not isinstance(fields.get(name), str) or (name == "message" and not fields[name]):
                raise ValueError("thread_reply_invalid: " + name)
        if state not in ("acknowledged", "final"):
            raise ValueError("thread_reply_invalid: state")
        extra = fields.keys() - {"message_id", "message", "state", "reply_set"}
        if extra:
            raise ValueError("thread_reply_invalid: " + min(extra))
        anchor, message = fields["message_id"], fields["message"]
    else:
        anchor = thread_direct._key(args.get("original_request_id"))
        message = record.text(args.get("message"))
        reason = args.get("stay_active_reason", "")
        if state != "final" or not isinstance(reason, str):
            raise ValueError("thread_reply_invalid")
        reason = record.text(reason.strip()) if reason.strip() else None
    members, frozen = select(conn, args, "delegated" if delegated else "saved", anchor)
    routes = {}
    ack = state == "acknowledged"
    for member in members:
        if delegated:
            route, identity, targets = _delegated(conn, ledger, writer, member)
            effective = identity
            assignment = thread_leads.current_assignment(conn, identity)
        else:
            src, route, assignment, ref, assigned = _request(
                conn, ledger, dict(args, original_request_id=member), auth, final=True)
            if member == anchor:
                source, result = src, ref
                if args.get("dispatch_id") != src.route_id:
                    raise ValueError("thread_reply_invalid")
            if not composite._admission_proven(conn, route, src):
                raise ValueError("thread_ledger_source_unavailable")
            identity, effective = src.identity, registry.canonical_thread_id(conn, assigned)
            targets = tags.live_tags(conn, ("operator_message", src.stream, member))
        stream = route["stream_id"]
        if frozen and (frozen["thread"] != identity or frozen["stream"] != stream
                       or frozen["assignment"] != assignment or frozen["revisions"][member] != _revision(conn, route)
                       or frozen["labels"] != sorted(tags.tag_text(t) for t in targets)):
            raise ValueError("thread_reply_set_stale")
        routes[member] = route

    dispatch = routes[anchor]["dispatch_id"]
    key = ("publish:" + dispatch + (":ack" if ack else "")) if delegated else "thread-answer-" + dispatch
    prior = conn.execute(f"SELECT * FROM {tags.PUBLICATION_TABLE} WHERE publication_key=?", (key,)).fetchone()
    if prior:
        classified = json.loads(prior["canonical_payload_json"]).get("classified_set")
        linked = {r[0] for r in conn.execute(f"""SELECT reply_to_message_id FROM {tags.PUBLICATION_TABLE}
            WHERE event_id=? AND stream_id=?""", (prior["event_id"], stream))}
        if (linked != set(routes) or not delegated and any(
                route["answered_by_event_id"] != prior["event_id"] for route in routes.values())):
            raise ValueError("thread_reply_conflict")
    else:
        for member, route in routes.items():
            if delegated and routing._member_answered_conn(conn, stream, member) and ack:
                raise ValueError("thread_reply_already_answered")
            if route["answered_by_event_id"] or routing._member_finalized_conn(conn, stream, member):
                raise ValueError("thread_reply_conflict")
        if delegated and not routing._member_answered_conn(conn, stream, anchor):
            classified = routing._classified_set_digest([tags.tag_text(t) for t in targets])
        current = conn.execute(registry.CURRENT + " AND t.thread_id=?", (ledger.composite_stream, effective)).fetchone()
        if not current or (current["state"] not in ("open", "finished") and not thread_lifecycle.scheduled_deferral(conn, effective)):
            raise ValueError("thread_transition_invalid")
    thread = conn.execute(registry.CURRENT + " AND t.thread_id=?", (ledger.composite_stream, identity)).fetchone()
    try:
        stored = publish.record(conn, stream=stream, thread=thread, writer=writer if delegated else assignment,
                                key=key, message=message, dispatch_id=dispatch, message_id=anchor, state=state,
                                classified_set=classified, destination=source, stay_active_reason=reason,
                                members=list(routes.values()), selector=args.get("reply_set"))
    except ValueError as exc:
        if str(exc) == "assistant_publication_idempotency_conflict":
            raise ValueError("thread_reply_conflict") from exc
        raise
    if not stored["duplicate"]:
        entry = tags.publication_entry(conn, stored, event=stored["event"])
        actor, generation = writer["stream_id"], writer["generation"]
        if delegated:
            if thread_home_route.marked(conn, stream, anchor):
                # The answer belongs to the marked thread. Its input keeps the Home tag.
                targets = [("thread", identity)]
            tags.add_tags(conn, entry, targets, origin="publish", actor=actor, generation=generation)
        else:
            tags.apply_tag(conn, entry, ("thread", identity), "add", origin="publish", actor=actor,
                           generation=generation, preserve_source=True)
            for route in routes.values():
                record.settle_wake(conn, identity, route["event_id"], actor, generation, stay_active_reason=reason)
        if not ack:
            from thread_status_reminders import explicit_final
            for member in members:
                if delegated and thread_home_route.marked(conn, stream, member):
                    thread_home_route.settle(conn, stream, member)
                explicit_final(conn, ledger, effective, actor, generation,
                               ("operator_message", stream, member), stored["event_id"])
    return stored if delegated else dict(result, state="answered", **publish.receipt(stored))
