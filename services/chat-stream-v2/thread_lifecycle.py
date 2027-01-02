"""Decisions attached to the registry's immutable state events."""

from contextlib import AsyncExitStack, ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import uuid

import thread_tags as tags
import thread_work

ACTIONS = frozenset({"thread.defer", "thread.retire", "thread.merge", "thread.merge.undo"})
PREVIEW = "thread.merge.preview"
LEGACY = frozenset({"thread.park", "thread.finish", "thread.reopen"})
STATE_EVENTS = "'opened','reopened','parked','finished','merged','merge_undo_open','merge_undo_finished'"
LEAD_RELEASE_EVENTS = "'parked','finished','merged'"
# State, event, allowed source states. Legacy same-state requests are no-ops;
# a new versioned park/finish can record a revised return or decision.
TRANSITIONS = {
    "thread.park": ("parked", "parked", {"open", "parked"}),
    "thread.reopen": ("open", "reopened", {"parked", "finished"}),
    "thread.finish": ("finished", "finished", {"open", "parked", "finished"}),
}
TRANSITIONS["thread.defer"] = TRANSITIONS["thread.park"]
TRANSITIONS["thread.retire"] = TRANSITIONS["thread.finish"]


def initialize(conn):
    thread_work.initialize(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_lifecycle_events (
        sequence INTEGER PRIMARY KEY REFERENCES v2_thread_events(sequence),
        request_id TEXT UNIQUE, request_json TEXT, decision_json TEXT NOT NULL,
        survivor_id TEXT REFERENCES v2_threads(thread_id))""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_lifecycle_survivor
        ON v2_thread_lifecycle_events(survivor_id,sequence)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_finish_decisions (
        request_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, operator_source TEXT,
        intent_json TEXT NOT NULL, entries INTEGER NOT NULL, refused TEXT)""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_thread_finish_instruction
        ON v2_thread_finish_decisions(thread_id,operator_source) WHERE operator_source IS NOT NULL""")


def details(conn, sequence):
    row = conn.execute("SELECT decision_json FROM v2_thread_lifecycle_events WHERE sequence=?",
                       (sequence,)).fetchone()
    return json.loads(row[0]) if row else None


def _latest_state(conn, thread_id):
    return conn.execute(f"""SELECT sequence,operation FROM v2_thread_events WHERE thread_id=?
        AND operation IN ({STATE_EVENTS})
        ORDER BY sequence DESC LIMIT 1""", (thread_id,)).fetchone()


def _scheduled(conn, decision):
    # Older restoration events kept the wake reference but did not record
    # whether the original park was a V2 deferral or an ordinary park.
    while decision and decision.get("action") == "restore_defer":
        if "retains_staffing" in decision:
            return decision["retains_staffing"] is True
        wake = details(conn, decision["restored_wake_id"])
        decision = details(conn, wake["return_id"]) if wake else None
    return bool(decision and decision.get("action") == "thread.defer" and decision.get("retains_staffing") is True)


def scheduled_deferral(conn, thread_id):
    state = _latest_state(conn, thread_id)
    return bool(state and state["operation"] == "parked" and _scheduled(conn, details(conn, state["sequence"])))


def projection(conn, thread_id):
    state = _latest_state(conn, thread_id)
    decision = details(conn, state["sequence"]) if state else None
    active_return = None
    resolution = None
    if state and decision:
        if state["operation"] == "parked":
            active_return = {"return_id": state["sequence"], **decision}
        elif state["operation"] in ("finished", "merged"):
            resolution = decision
        elif state["operation"] == "merge_undo_finished":
            finished = conn.execute("""SELECT sequence FROM v2_thread_events WHERE thread_id=?
                AND operation='finished' AND sequence<? ORDER BY sequence DESC LIMIT 1""",
                (thread_id, state["sequence"])).fetchone()
            resolution = details(conn, finished[0]) if finished else None
    return {"return": active_return, "resolution": resolution}


def managed(conn, thread_id):
    from thread_direct import audience
    if audience(conn, thread_id) is not None:
        return True
    return conn.execute("""SELECT 1 FROM v2_thread_events e
        LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
        WHERE (e.thread_id=? AND (e.operation='filed' OR d.sequence IS NOT NULL))
        OR d.survivor_id=? LIMIT 1""", (thread_id, thread_id)).fetchone() is not None


def proposal(conn, stream, action, args):
    """The desk cannot substitute a different action, target or reason after an answer."""
    from thread_registry import CURRENT
    identity, qid = args.get("thread_id"), args.get("ruling_id")
    if action not in ACTIONS | LEGACY or not isinstance(identity, str) or not isinstance(qid, str) or not qid:
        raise ValueError("thread_proposal_invalid")
    thread = conn.execute(CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
    if not thread:
        raise ValueError("thread_not_found")
    frozen = _request_json(action, dict(args, request_id=qid))
    values = json.loads(frozen)
    body = [f"{thread['title']} ({identity})"]
    for key in ("reason", "evidence", "due_at", "return_event", "survivor_id", "successor_id", "work_tags"):
        if key in values:
            body.append(key.replace("_", " ").capitalize() + " – " + str(values[key]))
    return {"question_id": qid, "dedup_key": "thread-decision-" + hashlib.sha256(frozen.encode()).hexdigest(),
            "title": action.removeprefix("thread.").replace(".", " ").capitalize() + " this thread?",
            "body": "\n\n".join(body), "response_mode": "single_choice",
            "options": [{"label": "Approve", "value": "approve"}, {"label": "Decline", "value": "decline"}]}


def require_authority(conn, stream, action, args, actor, generation, questions_path):
    if generation is None and isinstance(actor, str) and actor.startswith("operator:"):
        return
    denied = ValueError("thread_cleanup_unauthorized")
    if not questions_path or not isinstance(args.get("ruling_id"), str):
        raise denied
    expected = proposal(conn, stream, action, args)
    with tags.open_questions(questions_path) as db:
        row = tags.question_row(db, expected["question_id"])
    if not row or row["state"] not in ("answered", "consumed") or row["producer_stream_id"] != actor:
        raise denied
    envelope, answer = json.loads(row["envelope"]), json.loads(row["answer"] or "null")
    if (envelope.get("producer_session_generation") != generation
            or any(envelope.get(k) != v for k, v in expected.items())
            or not isinstance(answer, dict) or answer.get("actor_class") != "direct_operator"
            or answer.get("actor_verified") is not True or answer.get("selections") != ["approve"]
            or answer.get("custom_text") or answer.get("note")):
        raise denied


def check_pending(conn, stream, thread_id, *, preserve_owed=False, replacing=False, retained=()):
    from thread_home_route import marked
    from thread_reply_duty import show

    replies, _ = show(conn, stream, thread_id)
    # A marked duty moves to the new lead, so it never keeps an unresponsive one in place.
    held = [item for item in replies["held"] if not (replacing and marked(conn, stream, item["message_id"]))]
    from thread_direct import pending
    if held or pending(conn, thread_id):
        raise ValueError("thread_pending_reply")
    from thread_registry import thread_source_ids
    sources = json.dumps(thread_source_ids(conn, thread_id))
    if not preserve_owed and conn.execute("""SELECT 1 FROM v2_assistant_owed o JOIN json_each(o.source_ids) source
            JOIN v2_thread_tags t ON t.subject_id=source.value AND t.subject_stream=o.stream_id
            WHERE o.stream_id=? AND o.state='open'
            AND NOT EXISTS (SELECT 1 FROM v2_promise_threads p WHERE p.owed_id=o.owed_id)
            AND t.subject_kind='operator_message'
            AND t.target_kind='thread' AND t.retired_at IS NULL
            AND o.owed_id NOT IN (SELECT value FROM json_each(?))
            AND t.target_id IN (SELECT value FROM json_each(?)) LIMIT 1""",
                    (stream, json.dumps(retained), sources)).fetchone():
        raise ValueError("thread_commitment_pending")


def check_close(conn, thread_id, questions_path, report_error, *, return_delegations=False, marks=()):
    """Additional work that follows the thread through reassignment and deferral."""
    from thread_registry import thread_source_ids

    sources = thread_source_ids(conn, thread_id)
    from thread_organization import unanswered
    stream = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (thread_id,)).fetchone()
    # Only the desk's quiet review can weigh filed Chat waiting marks itself.
    # Unfiled sends and outstanding public routes still guard the decision.
    if stream and unanswered(conn, None if return_delegations else stream[0], None,
                             marks=marks).intersection(sources):
        raise ValueError("thread_pending_reply")
    if questions_path:
        with tags.open_questions(questions_path) as db:
            # Legacy stores have no explicit binding. An answer is still owed
            # to the handler until Notify has proof of delivery (consumed).
            if next(thread_work.question_work(conn, db, sources), None):
                raise ValueError("thread_question_pending")
    if report_error:
        raise ValueError(report_error)


def governed(conn, thread_id, action, args):
    return action in ACTIONS or managed(conn, thread_id) or any(
        key in args for key in ("expected_revision", "reason", "evidence", "due_at", "return_event"))


def transition_guard(conn, stream, thread_id, action, args, actor, generation, questions_path, *, desk_merge=False):
    """Shared commit-time guard. Legacy unmanaged actions retain their old contract."""
    from thread_registry import revision

    if not governed(conn, thread_id, action, args):
        return False
    if not desk_merge:
        require_authority(conn, stream, action, args, actor, generation, questions_path)
    if args.get("expected_revision") != revision(conn, thread_id, questions_path):
        raise ValueError("thread_revision_conflict")
    # Merge checks both sides together in _merge_plan.
    if action in {"thread.park", "thread.defer", "thread.finish", "thread.retire", "thread.lead.clear", "thread.lead.set"}:
        check_pending(conn, stream, thread_id, replacing=action == "thread.lead.set")
    if action in {"thread.finish", "thread.retire"}:
        from thread_promises import guard_close
        guard_close(conn, stream, thread_id)
    return True


def _text(value, error):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(error)
    return value.strip()


def _request_json(action, args):
    # Ignore transport fields (the same request enters through request() or handle()).
    names = ("thread_id", "request_id", "expected_revision", "reason", "evidence",
             "due_at", "return_event", "successor_id", "survivor_id",
             "expected_survivor_revision", "ruling_id", "ruling_message_id", "work_tags")
    if action == "thread.finish":
        names += ("expected_lead", "operator_source", "final", "members")
    if action == "thread.answer.v2":
        names += ("original_request_id", "dispatch_id", "state")
    fields = {key: args[key] for key in names if key in args}
    return json.dumps({"action": action, **fields}, sort_keys=True, separators=(",", ":"), allow_nan=False)


def replay(conn, thread_id, action, args, actor, generation):
    request_id = args.get("request_id")
    if request_id is None:
        return False
    _text(request_id, "thread_request_id_invalid")
    row = conn.execute("""SELECT e.thread_id,e.actor,e.actor_generation,d.request_json
        FROM v2_thread_lifecycle_events d JOIN v2_thread_events e USING(sequence)
        WHERE d.request_id=?""", (request_id,)).fetchone()
    if row is None:
        return False
    if tuple(row) != (thread_id, actor, generation, _request_json(action, args)):
        raise ValueError("thread_request_conflict")
    return True


def _write(conn, thread_id, operation, decision, actor, generation, *, action=None, args=None, survivor=None):
    from thread_registry import resolve
    from store_work_lanes import require_accountable_source_retained, sync_accountable_staffing_conn

    if operation in {"finished", "merged", "merge_undo_finished"}:
        require_accountable_source_retained(conn, thread_id)

    sequence = conn.execute("""INSERT INTO v2_thread_events
        (thread_id,operation,actor,actor_generation,created_at) VALUES (?,?,?,?,?)""",
        (thread_id, operation, actor, generation, tags.timestamp())).lastrowid
    conn.execute("""INSERT INTO v2_thread_lifecycle_events
        (sequence,request_id,request_json,decision_json,survivor_id) VALUES (?,?,?,?,?)""",
        (sequence, args and args["request_id"], args and _request_json(action, args),
         json.dumps(decision, sort_keys=True, allow_nan=False), survivor))
    tags.ensure_entry(conn, resolve(conn, sequence))
    if operation == "parked":
        sync_accountable_staffing_conn(conn, thread_id, sequence, actor, generation)
    return sequence


def _date(value):
    try:
        return tags.timestamp(tags.instant(value))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("thread_return_date_invalid") from exc


def _return(conn, stream, thread_id, args):
    due_at = _date(args["due_at"]) if args.get("due_at") is not None else None
    event = args.get("return_event")
    observable = (isinstance(event, dict) and set(event) == {"thread_id", "state"}
                  and event["state"] == "finished" and isinstance(event["thread_id"], str)
                  and event["thread_id"] != thread_id and conn.execute(
                      "SELECT 1 FROM v2_threads WHERE thread_id=? AND stream_id=?",
                      (event["thread_id"], stream)).fetchone() is not None)
    if due_at is None and not observable:
        raise ValueError("thread_return_required")
    observed = _latest_state(conn, event["thread_id"]) if observable else None
    observed_sequence = observed["sequence"] if observed and observed["operation"] in (
        "finished", "merged", "merge_undo_finished") else None
    return {"due_at": due_at, "return_event": event, "observable": bool(observable),
            "observed_event_sequence": observed_sequence}


def _merge_plan(conn, stream, identity, survivor, questions_path, guard=None, *, operator=False):
    from thread_registry import canonical_thread_id, thread_source_ids, revision, CURRENT
    from store_work_lanes import require_accountable_source_retained

    if not isinstance(survivor, str) or survivor == identity:
        raise ValueError("thread_merge_invalid")
    require_accountable_source_retained(conn, identity)
    source = conn.execute(CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
    target = conn.execute(CURRENT + " AND t.thread_id=?", (stream, survivor)).fetchone()
    if (source is None or target is None or canonical_thread_id(conn, identity) != identity
            or canonical_thread_id(conn, survivor) != survivor or len(thread_source_ids(conn, identity)) != 1):
        raise ValueError("thread_merge_invalid")
    if source["state"] not in {"open", "finished"} or target["state"] != "open":
        raise ValueError("thread_merge_state_conflict")
    from thread_direct import audience, membership
    owner = audience(conn, survivor)
    sources = (identity, *thread_source_ids(conn, survivor))
    for key in sources:
        if audience(conn, key) != owner:
            raise ValueError("thread_merge_access_conflict")
        # Legacy direct tags carry no proof of a compatible audience.
        for row in conn.execute("""SELECT DISTINCT subject_stream FROM v2_thread_tags
                WHERE target_kind='thread' AND target_id=? AND subject_kind IN ('direct_message','direct_reply')""",
                (key,)):
            if owner is None or membership(conn, row[0]) != key:
                raise ValueError("thread_merge_access_conflict")
    # One filing can join several tags on either side. Exempt only its own owed ID.
    filings = {}
    if operator and guard:
        from thread_duties import filing
        filings = {k: item for k in sources if (item := filing(conn, stream, k))}
    retained = [item["owed_id"] for item in filings.values()]
    for key in sources:
        check_pending(conn, stream, key, retained=retained)
    from thread_promises import guard_close
    guard_close(conn, stream, identity)
    if guard:
        for side in (identity, survivor):
            if filings:
                guard(conn, side, filings)
            else:
                guard(conn, side)
    import thread_leads as leads
    links = [dict(row) for row in conn.execute("""SELECT subject_kind,subject_stream,subject_id
        FROM v2_thread_tags WHERE target_kind='thread' AND target_id=? AND retired_at IS NULL
        ORDER BY subject_kind,subject_stream,subject_id""", (identity,))]
    return {"thread_id": identity, "survivor_id": survivor, "source_state": source["state"],
            "expected_revision": revision(conn, identity, questions_path), "expected_survivor_revision": revision(conn, survivor, questions_path),
            "links": links, "released_lead": leads.current_lead(conn, identity)}


def request(conn, stream, action, args, actor, generation, current, *, questions_path=None, report_error=None,
            desk_merge=False, desk_cleanup=False, validate_split=None, register_detached=None, guard=None):
    from thread_registry import _show, canonical_thread_id, revision

    identity = current["thread_id"]
    operator = generation is None and isinstance(actor, str) and actor.startswith("operator:")
    if action == PREVIEW:
        return _merge_plan(conn, stream, identity, args.get("survivor_id"), questions_path, guard, operator=operator)
    if generation is not None and isinstance(args.get("ruling_id"), str):
        args = dict(args, request_id="ruling:" + args["ruling_id"])
    if replay(conn, identity, action, args, actor, generation):
        return _show(conn, stream, identity, questions_path=questions_path)
    if desk_cleanup:
        from thread_organization import unanswered, waiting
        if args.get("expected_revision") != revision(conn, identity, questions_path):
            raise ValueError("thread_revision_conflict")
        from thread_registry import thread_source_ids
        sources = thread_source_ids(conn, identity)
        if unanswered(conn, stream, actor).intersection(sources):
            if action == "thread.finish":
                from thread_reconciliation import blocking_native_ids
                ids = blocking_native_ids(conn, stream, actor, sources)
                if ids:
                    detail = json.dumps(ids, separators=(",", ":"))
                    raise ValueError("thread_pending_reply: blocking_message_ids=" + detail)
            raise ValueError("thread_pending_reply")
        if waiting(conn, identity, questions_path):
            raise ValueError("thread_question_pending")
        for key in sources:
            check_pending(conn, stream, key, preserve_owed=True)
        if action == "thread.finish":
            # Legacy desk commitments survive cleanup. A thread promise still needs its owner.
            from thread_promises import guard_close
            guard_close(conn, stream, identity)
        else:
            check_close(conn, identity, questions_path, report_error)
    else:
        transition_guard(conn, stream, identity, action, args, actor, generation, questions_path, desk_merge=desk_merge)
    _text(args.get("request_id"), "thread_request_id_invalid")
    if canonical_thread_id(conn, identity) != identity and action != "thread.merge.undo":
        raise ValueError("thread_merged")
    reason = args.get("reason")
    if action == "thread.retire" and reason is None and args.get("successor_id") is not None:
        reason = "Superseded"
    decision = {"action": action, "expected_revision": args["expected_revision"],
                "reason": _text(reason, "thread_reason_required")}
    if desk_cleanup:
        decision["ruling_message_id"] = args["ruling_message_id"]
    if args.get("ruling_id") is not None:
        decision["ruling_id"] = args["ruling_id"]
    survivor = None
    state = current["state"]
    if action in TRANSITIONS:
        _, operation, allowed = TRANSITIONS[action]
        if action == "thread.reopen" and state == "open" and current_wake(conn, identity):
            # A permanent return supersedes the wake without a second activation.
            operation = "wake_confirmed"
        elif state not in allowed:
            raise ValueError("thread_transition_invalid")
    if action in {"thread.defer", "thread.park"}:
        decision.update(_return(conn, stream, identity, args))
        if action == "thread.defer":
            from thread_direct import audience
            decision["retains_staffing"] = audience(conn, identity) is None
        if managed(conn, identity) and not decision.get("retains_staffing"):
            # A managed return cannot release the only conversational owner.
            # The existing scheduled deferral retains its lead.
            from thread_promises import guard_close
            guard_close(conn, stream, identity)
    elif action in {"thread.finish", "thread.retire"}:
        if action == "thread.finish":
            decision["evidence"] = ("Operator ruling recorded by the desk" if desk_cleanup
                                    else _text(args.get("evidence"), "thread_finish_evidence_required"))
        if args.get("successor_id") is not None:
            successor = args["successor_id"]
            if successor == identity or not isinstance(successor, str) or not conn.execute(
                    "SELECT 1 FROM v2_threads WHERE stream_id=? AND thread_id=?", (stream, successor)).fetchone():
                raise ValueError("thread_successor_invalid")
            decision["successor_id"] = successor
        check_close(conn, identity, questions_path, report_error)
        if guard:
            guard(conn, identity)
    elif action == "thread.merge":
        plan = _merge_plan(conn, stream, identity, args.get("survivor_id"), questions_path, guard, operator=operator)
        survivor = plan["survivor_id"]
        if args.get("expected_survivor_revision") != plan["expected_survivor_revision"]:
            raise ValueError("thread_revision_conflict")
        decision.update(source_state=state, survivor_id=survivor, released_lead=plan["released_lead"],
                        expected_survivor_revision=plan["expected_survivor_revision"])
        operation = "merged"
    elif action == "thread.merge.undo":
        survivor = canonical_thread_id(conn, identity)
        if survivor == identity or args.get("survivor_id", survivor) != survivor:
            raise ValueError("thread_merge_invalid")
        if args.get("expected_survivor_revision") != revision(conn, survivor, questions_path):
            raise ValueError("thread_revision_conflict")
        merge = details(conn, _latest_state(conn, identity)["sequence"])
        decision.update(survivor_id=survivor, expected_survivor_revision=args["expected_survivor_revision"])
        if validate_split:
            decision["work_tags"] = validate_split(conn, dict(args, survivor_id=survivor))
        elif "work_tags" in args:
            raise ValueError(thread_work.INVALID)
        operation = "merge_undo_" + merge["source_state"]
    elif action not in TRANSITIONS:
        raise ValueError("thread_action_invalid")
    sequence = _write(conn, identity, operation, decision, actor, generation, action=action, args=args, survivor=survivor)
    if decision.get("work_tags"):
        thread_work.apply(conn, identity, sequence, decision["work_tags"])
    goes_on(conn, operation, actor, {identity, survivor} - {None}, questions_path, approved="ruling_id" in decision)
    if operation == "merged":
        import thread_staffing
        thread_staffing.merged(conn, identity, survivor)
    if action == thread_work.UNDO and register_detached:
        assigned = any(item["thread_id"] == identity for item in decision.get("work_tags", ()))
        register_detached(conn, identity, assigned)
    return _show(conn, stream, identity, questions_path=questions_path)


def _returns(conn, column, key):
    # A wake keeps the original schedule until an explicit decision, a due
    # return or settlement. Non-state events (including lead changes) do not.
    rows = conn.execute(f"""SELECT t.thread_id,e.sequence,e.operation,d.decision_json
        FROM v2_threads t JOIN v2_thread_events e ON e.sequence=(
            SELECT sequence FROM v2_thread_events WHERE thread_id=t.thread_id
            AND operation IN ({STATE_EVENTS},'wake_confirmed') ORDER BY sequence DESC LIMIT 1)
        JOIN v2_thread_lifecycle_events d USING(sequence)
        WHERE t.{column}=? AND e.operation IN ('parked','reopened') ORDER BY e.sequence""", (key,))
    for row in rows:
        decision = json.loads(row["decision_json"])
        if row["operation"] == "parked":
            yield {"thread_id": row["thread_id"], "return_id": row["sequence"], **decision}
        elif decision.get("action") == "message_wake":
            original = decision["return_id"]
            yield {"thread_id": row["thread_id"], "return_id": original, **details(conn, original),
                   "wake_id": row["sequence"], "first_event_id": decision["first_event_id"]}


def pending_returns(conn, stream):
    return list(_returns(conn, "stream_id", stream))


def current_wake(conn, thread_id):
    item = next(_returns(conn, "thread_id", thread_id), None)
    if item and "wake_id" in item:
        return item


def _ready(conn, item, stamp):
    trigger = item.get("observed_event_sequence")
    if trigger is None and item.get("observable"):
        row = conn.execute("""SELECT sequence FROM v2_thread_events WHERE thread_id=?
            AND operation IN ('finished','merged','merge_undo_finished') AND sequence>?
            ORDER BY sequence LIMIT 1""", (item["return_event"]["thread_id"], item["return_id"])).fetchone()
        trigger = row[0] if row else None
    if trigger is not None or item["due_at"] is not None and item["due_at"] <= stamp:
        return item | {"trigger_sequence": trigger}


def due_returns(conn, stream, now=None):
    """Read-only due projection, shared by maintenance and cleanup preview."""
    if isinstance(now, (float, int)):
        now = datetime.fromtimestamp(now, timezone.utc)
    stamp = _date(now) if isinstance(now, str) else tags.timestamp(now)
    return [ready for item in pending_returns(conn, stream) if (ready := _ready(conn, item, stamp))]


def _consume(conn, item):
    operation = "wake_confirmed" if "wake_id" in item else "reopened"
    _write(conn, item["thread_id"], operation, {"action": "due_return", "return_id": item["return_id"],
           "reason": item["reason"], "due_at": item["due_at"], "trigger_sequence": item["trigger_sequence"]},
           "daemon", None)


def due(conn, stream, now=None):
    """Consume due returns within the caller's writer transaction, alongside any notice."""
    if not conn.in_transaction:
        raise RuntimeError("thread returns require the writer transaction")
    ready = due_returns(conn, stream, now)
    for item in ready:
        _consume(conn, item)
    return ready


def wake_on_message(conn, thread_id, event_id, actor):
    """Only called for a new operator route, inside its admission transaction."""
    item = next(_returns(conn, "thread_id", thread_id), None)
    if not item or "wake_id" in item:
        return
    if ready := _ready(conn, item, tags.timestamp()):
        _consume(conn, ready)
    else:
        _write(conn, thread_id, "reopened", {"action": "message_wake", "return_id": item["return_id"],
               "first_event_id": event_id}, actor, None)


def settle_return(conn, item, actor, generation, reason):
    from thread_leads import lead_may_read

    identity = item["thread_id"]
    if ready := _ready(conn, item, tags.timestamp()):
        _consume(conn, ready)
    elif isinstance(reason, str) and reason.strip() and lead_may_read(conn, actor, generation, identity):
        _write(conn, identity, "wake_confirmed", {"action": "stay_active", "wake_id": item["wake_id"],
               "reason": reason.strip()}, actor, generation)
    else:
        decision = {k: item[k] for k in ("reason", "due_at", "return_event", "observable", "observed_event_sequence")}
        decision.update(action="restore_defer", restored_wake_id=item["wake_id"], missing_reason=True,
                        retains_staffing=_scheduled(conn, item))
        _write(conn, identity, "parked", decision, "daemon", None)


# -- the one finish ------------------------------------------------------------

#: How long a finish waits before it looks again. A message in transit has its receipt within this time.
TRANSIT = timedelta(seconds=30)


class Wait(Exception):
    """The finish has to wait for something that ends by itself or by the operator."""

    def __init__(self, code, retry_at=None):
        super().__init__(code)
        self.code, self.retry_at = code, retry_at


#: Why a finish waits and who ends that. Without a time it ends only by somebody's word.
WAITS = {
    "thread_replacement_pending": "The thread is changing its agent, and the service ends that change by itself.",
    "thread_review_busy": "A review of a report is being saved, which ends by itself.",
    "thread_report_pending": "The operator has comments or choices on a report that are not sent yet or still on their "
                             "way. Only the operator can send or delete them.",
    "thread_pending_reply": "A message is on its way to the agent. It arrives or fails by itself.",
    "thread_kept_open": "The thread is marked to stay open. Only the operator's word ends that earlier.",
    "thread_show_first": "The operator wants to see the result first and has not approved closing yet. If they have no "
                         "card, offer it with thread place and a review of kind close.",
    "thread_refusal_unruled": "An agent in this thread was stopped because its AI provider refused the work. "
                              "Your assistant has to clear it first, with agent-orch agent-stop rule.",
}
REFUSED = {
    "thread_revision_conflict": "Something new happened in the thread after the finish was asked for.",
    "thread_merged": "The thread was combined into another one in the meantime.",
}


ORDERED = ("The operator has already asked to close this thread. That waits, and the service carries it out by itself. "
           "This finish would have to wait too, so nothing was changed.")


def wait_words(code, retry_at=None):
    """Why a finish waits, who ends that and when the service looks again."""
    return (f"Not finished yet. {WAITS.get(code, f'Something has to end first ({code}).')} " +
            (f"The service tries it again by itself after {retry_at}." if retry_at else
             "The service looks every few minutes and finishes the thread as soon as that has ended."))


def refused_words(code):
    """Why a finish that waited was given back to the desk."""
    return f"{REFUSED.get(code, f'The service could not repeat the finish ({code}).')} Read the thread and decide again."


def lead_command(identity):
    """How a lead ends its thread and itself, ready to copy. Nobody else may use it."""
    return (f'agent-orch thread-ledger thread finish {identity} --operator-source MESSAGE_ID '
            '--final "YOUR LAST ANSWER" --covers KIND STREAM MESSAGE_ID')


def lead_words(identity):
    return ("When the operator tells you to close this thread and yourself, run:\n"
            f"{lead_command(identity)}\n"
            "MESSAGE_ID is the message that says so. Repeat --covers for each message your last answer settles. The rest "
            f"goes to the desk. KIND, STREAM and MESSAGE_ID stand in\n"
            f"agent-orch thread-ledger timeline --thread {identity} --full --json")


#: The one row of a thread that is no instruction: the last word against finishing it. No caller may use this key.
LATER = "later-word:"


def mark_start(conn):
    """Of the time before this version nobody knows which word came last. It ends here, in every thread.

    An instruction to a lead has to be newer, and with this row the revision is another one."""
    conn.execute("""INSERT OR IGNORE INTO v2_thread_finish_decisions
        SELECT ?,'',NULL,json_object('tag',(SELECT coalesce(max(id),0) FROM v2_thread_tags)),?,'thread_revision_conflict'""",
        (LATER, tags.send_receipt_high_water(conn)))


def instruction(conn, request, actor):
    """The stored instruction that this request repeats, or None for a new one. Only the open task can resume it.

    The request ID names it, and for a lead also the operator's message, with another ID or none. What has ended stays
    ended, for everybody."""
    key, source = request.get("request_id"), request.get("operator_source")
    if isinstance(key, str) and key.startswith(LATER):
        raise ValueError("thread_request_id_invalid")
    rows = conn.execute("""SELECT request_id,intent_json,refused FROM v2_thread_finish_decisions
        WHERE request_id=? OR thread_id=? AND operator_source=?""", (key, request["thread_id"], source)).fetchall()
    if not rows:
        return None
    if len(rows) > 1:
        raise ValueError("thread_request_conflict")
    if rows[0]["refused"]:
        raise ValueError(rows[0]["refused"])
    stored = json.loads(rows[0]["intent_json"])
    # A lead has no ID to keep, and its words are compared with the ones that were published.
    free = ("request_id", "expected_revision", "final") if source else ("expected_revision",)
    if {name: value for name, value in stored.items() if name not in free} != json.loads(json.dumps(
            {**{name: value for name, value in request.items() if name not in free}, "actor": actor})):
        raise ValueError("thread_request_conflict")
    if not source and stored["expected_revision"] != request.get("expected_revision"):
        raise ValueError("thread_revision_conflict")
    del stored["actor"]
    return stored


def unnamed(conn, request):
    """The ID of a call that sends none: the same words on the same state are one instruction.

    One that a hold withdrew also stays the same for as long as that hold stands."""
    from thread_review import _kept_open, _record

    said = {name: value for name, value in request.items() if name not in ("request_id", "expected_revision")}
    if _kept_open(_record(conn, request["thread_id"])):
        for key, intent in conn.execute("""SELECT request_id,intent_json FROM v2_thread_finish_decisions
                WHERE thread_id=? AND refused='thread_kept_open' ORDER BY entries DESC""", (request["thread_id"],)):
            if said.items() <= json.loads(intent).items():
                return key
    return "finish-" + hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:32]


def approval(conn, identity, key):
    """What the operator approved with this answer, or None. The card and the state may have moved since."""
    row = conn.execute("""SELECT intent_json,refused FROM v2_thread_finish_decisions
        WHERE thread_id=? AND json_extract(intent_json,'$.answer.request_id')=?""", (identity, key)).fetchone()
    if row and row["refused"]:
        raise ValueError(row["refused"])
    return row and json.loads(row["intent_json"])


def _accept(conn, request, actor):
    """A new instruction is the only one from here on. The one that waited is over, whether this one waits or finishes."""
    import thread_staffing

    if (prior := waiting(conn, request["thread_id"])) and prior["request_id"] != request["request_id"]:
        refuse(conn, prior, "thread_revision_conflict")
        if actor["role"] != "operator":
            thread_staffing.ended(conn, prior, "thread_revision_conflict")
    conn.execute("INSERT INTO v2_thread_finish_decisions VALUES (?,?,?,?,?,NULL)",
        (request["request_id"], request["thread_id"], request.get("operator_source"),
         json.dumps({**request, "actor": actor}, sort_keys=True), tags.send_receipt_high_water(conn)))


def later_word(conn, identity, questions_path):
    """A word against finishing. Whatever was asked for before it, seen or not, can no longer close the thread."""
    from thread_registry import state

    before = state(conn, identity, questions_path)
    conn.execute("""INSERT INTO v2_thread_finish_decisions VALUES (?,?,NULL,?,?,'thread_revision_conflict')
        ON CONFLICT(request_id) DO UPDATE SET intent_json=excluded.intent_json,entries=excluded.entries""",
        (LATER + identity, identity, json.dumps({"token": uuid.uuid4().hex}), tags.send_receipt_high_water(conn)))
    # The word itself is no news for a review of the thread as it stood.
    conn.execute("UPDATE v2_thread_reviews SET revision=? WHERE thread_id=? AND revision=?",
                 (state(conn, identity, questions_path), identity, before))


def goes_on(conn, operation, actor, threads, questions_path, *, approved=False):
    """An instruction given before belongs to the thread as it was. Only the operator can put off what they asked for,
    in person or by approving what the desk proposed."""
    if operation in {"reopened", "wake_confirmed", "merged", "merge_undo_open", "merge_undo_finished"} or (
            operation == "parked" and (approved or actor.startswith("operator:"))):
        for identity in threads:
            later_word(conn, identity, questions_path)


def later_words(conn, sources):
    """The last word against finishing in each of these threads, with the place of the newest message before it."""
    return [tuple(row) for row in conn.execute("""SELECT request_id,intent_json,entries FROM v2_thread_finish_decisions
        WHERE request_id IN (SELECT ? || value FROM json_each(?)) ORDER BY request_id""", (LATER, json.dumps(sources)))]


def spoken_against(conn, sources):
    """The place in the order of receipts after which a message can tell to close these threads."""
    return max((place for *_, place in later_words(conn, [*sources, ""])), default=0)


def refuse(conn, intent, code):
    """Over for good. The first reason stays."""
    conn.execute("UPDATE v2_thread_finish_decisions SET refused=? WHERE request_id=? AND refused IS NULL",
                 (code, intent["request_id"]))


def waiting(conn, identity):
    """The finish of this thread that has to wait, as its task stored it, or None."""
    import thread_staffing

    task = thread_staffing.open_task(conn, identity)
    return json.loads(task["finish_intent"]) if task and task["finish_intent"] else None


def _as_asked(conn, ledger, request, now):
    """Whether the thread is still the one this finish was asked for. `now` is its revision.

    An answer to a question does not end a Delete of the operator that waits. Every other change ends each finish."""
    from thread_registry import revision

    if request.get("expected_revision") == now:
        return True
    held = waiting(conn, request["thread_id"])
    return bool(held and held["request_id"] == request.get("request_id") and held.get("but_for_answers")
                and held["expected_revision"] == request.get("expected_revision")
                and held["but_for_answers"] == revision(conn, request["thread_id"], ledger.questions_path, answers=False))


def withdraw(conn, identity):
    """The later word is to keep the thread open, so a finish that still waits is over. Returns whether there was one, or
    what the operator had asked for."""
    import thread_staffing

    task = thread_staffing.open_task(conn, identity)
    ending = (thread_staffing.FINISH, thread_staffing.ENDED)
    if not task or not set(ending) & set(thread_staffing._causes(task)):
        return False
    asked = None
    if intent := waiting(conn, identity):
        asked = thread_staffing.asked(conn, intent)
        refuse(conn, intent, "thread_kept_open")
    conn.execute("UPDATE v2_thread_review_jobs SET finish_intent=NULL,task_due_at=NULL WHERE thread_id=?", (identity,))
    thread_staffing._drop(conn, task, *ending)
    return asked or True


def finish(conn, ledger, intent, actor, review, *, words=None):
    """Finish a thread for the desk, for its lead or for the operator. Everything that still waits becomes the desk's.

    The caller owns the locks and the transaction. `actor` holds role, actor and generation, already verified, and
    `review` the facts of the review lock. `words(conn, args, new)` judges a lead's new instruction and publishes its
    last words. A finish that has to wait writes only its task and returns `wait_code`."""
    from thread_direct import audience
    from thread_organization import _operator_reference, open_owed
    from thread_registry import _show, canonical_thread_id, revision, thread_source_ids
    import thread_archive
    import thread_duties
    import thread_home
    import thread_leads as leads
    import thread_public_append
    import thread_replace
    import thread_rolling
    import thread_staffing

    identity, stream, action = intent["thread_id"], ledger.composite_stream, "thread.finish"
    writer, generation = actor["actor"], actor["generation"]
    args = {key: value for key, value in intent.items() if key not in ("actor", "wait_code", "retry_at", "but_for_answers")}
    if not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity):
        raise ValueError("thread_id_invalid")
    thread_home.require_ordinary(conn, identity)
    if audience(conn, identity) is not None:
        raise ValueError("thread_direct_unauthorized")
    _text(args.get("request_id"), "thread_request_id_invalid")
    stored = instruction(conn, args, actor)
    args = stored or args
    ordered = waiting(conn, identity)
    if ordered and (stored or actor["role"] == "operator" or ordered["actor"]["role"] != "operator"
                    or not _as_asked(conn, ledger, ordered, revision(conn, identity, ledger.questions_path))):
        ordered = None
    if words:
        words(conn, args, stored is None)
    current = _show(conn, stream, identity, questions_path=ledger.questions_path)
    current["open_owed_ids"] = open_owed(conn, stream, thread_source_ids(conn, identity))
    if replay(conn, identity, action, args, writer, generation):
        return current
    if canonical_thread_id(conn, identity) != identity:
        raise ValueError("thread_merged")
    lead = leads.current_lead(conn, identity)
    if not _as_asked(conn, ledger, args, current["revision"]) or "expected_lead" in args and args["expected_lead"] != lead:
        raise ValueError("thread_revision_conflict")
    if current["state"] == "finished":
        return current
    if stored and (waiting(conn, identity) or {}).get("request_id") != args["request_id"]:
        raise ValueError("thread_revision_conflict")
    import home_results
    home_results.guard_close(conn, stream, identity)
    reason = _text(args.get("reason"), "thread_reason_required")
    thread_public_append.desk_cleanup_sources(conn, ledger, identity)
    # The desk needs no ruling to finish. One that it names has to be real, or the record would claim it.
    if (ruling := args.get("ruling_message_id")) is not None and not (isinstance(ruling, str) and _operator_reference(
            conn, ledger, ruling, writer, thread_id=identity)):
        raise ValueError("thread_cleanup_unauthorized")
    if actor["role"] == "desk":
        task = thread_staffing.open_task(conn, identity)
        if task and thread_staffing.DONE in thread_staffing._causes(task):
            thread_staffing.Scan(conn, ledger).check_discussion(task)
    if not stored:
        _accept(conn, args, actor)
    try:
        _require_quiet(conn, identity, review, consent=actor["role"] == "operator")
    except Wait as wait:
        if ordered:  # The transaction takes everything back. Only a newer word of the operator replaces theirs.
            raise ValueError("thread_operator_finish_waiting: " + ORDERED) from None
        intent = {**args, "actor": actor, "wait_code": wait.code, "retry_at": wait.retry_at and tags.timestamp(wait.retry_at)}
        if actor["role"] == "operator" and "answer" not in args:
            intent["but_for_answers"] = revision(conn, identity, ledger.questions_path, answers=False)
        task = thread_staffing.require_task(conn, identity, thread_staffing.FINISH, intent=intent)
        return {**current, "task_id": task, "wait_code": wait.code, "retry_at": intent["retry_at"]}
    decision = {"action": action, "expected_revision": args["expected_revision"], "reason": reason}
    if evidence := args.get("evidence") or args.get("operator_source"):
        decision["evidence"] = evidence
    if ruling:
        decision["ruling_message_id"] = ruling
    left = thread_duties.gather(conn, ledger, current, review,
                                owner_decision=decision if actor["role"] == "operator" else None)
    if left and not ledger.composite.enabled:
        raise ValueError(left[0].refusal)  # Without an assistant nobody could take it.
    # Before the event, which ends the assignment that names the agent.
    thread_archive.record(conn, args["request_id"], identity, writer, args["expected_revision"], lead)
    for number, agent in enumerate(thread_replace.abandon(conn, identity)):
        if agent != lead:
            thread_archive.record(conn, f"{args['request_id']}:{number}", identity, writer, args["expected_revision"], agent)
    thread_duties.release_lanes(conn, identity, writer, generation, args["request_id"])
    sequence = _write(conn, identity, "finished", decision, writer, generation, action=action, args=args)
    if answer := args.get("answer"):
        thread_rolling.record_answer(conn, answer)
    owed = thread_duties.transfer(conn, ledger, identity, left)
    thread_staffing.finish_task(conn, identity, sequence)
    return {**_show(conn, stream, identity, questions_path=ledger.questions_path), "duties": owed,
            "open_owed_ids": current["open_owed_ids"]}


def input_in_flight(conn, identity, *, strict=False):
    """The same admission barrier for a discussion review and the eventual finish."""
    from thread_native import chat_input, unfiled_sends
    from thread_registry import thread_source_ids

    sources = thread_source_ids(conn, identity)
    if conn.execute("""SELECT 1 FROM v2_chat_send_fences WHERE thread_id IN (SELECT value FROM json_each(:ids))
            UNION ALL SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id IN (SELECT value FROM json_each(:ids))""",
            {"ids": json.dumps(sources)}).fetchone():
        return True
    # A send without its receipt can still arrive. Later than this it is the desk's to find out.
    sent = [attempts[0]["created_at"] for thread, _, _, attempts in unfiled_sends(conn) if thread in sources]
    sent += [at for *_, at in chat_input(conn, sources) if at]
    return bool(strict and sent) or any(tags.instant(at) + TRANSIT > datetime.now(timezone.utc) for at in sent)


def _require_quiet(conn, identity, review, *, consent):
    """The few things a finish waits for. The operator's own confirmed Delete is stronger than an earlier hold."""
    from thread_review import _kept_open, _record
    from thread_review_events import job
    import thread_replace

    soon = datetime.now(timezone.utc) + TRANSIT
    if change := thread_replace.running(conn, identity):
        raise Wait(thread_replace.PENDING, min(soon, max(tags.instant(change["deadline"]), datetime.now(timezone.utc))))
    if review["busy"]:
        raise Wait("thread_review_busy", soon)
    if any(item["kind"] in ("submitting", "unsent") for item in review["reports"]):
        raise Wait("thread_report_pending", soon)
    if input_in_flight(conn, identity):
        raise Wait("thread_pending_reply", soon)
    if consent:
        return
    record, row = _record(conn, identity), job(conn, identity)
    if _kept_open(record):
        raise Wait("thread_kept_open", record["keep_open_until"] and tags.instant(record["keep_open_until"]))
    if row and row["show_first"]:
        raise Wait("thread_show_first")


def reserve_discussion(readers, ledger):
    """Pin the question state across the input and pending-work reads. Never wait on a writer."""
    try:
        if thread_work._external(readers, ledger.questions_path, True) is None:
            raise ValueError("thread_revision_conflict")
    except (sqlite3.Error, OSError) as exc:
        raise ValueError("thread_revision_conflict") from exc


async def close(ledger, intent, auth, *, authorize=None, admit=None, words=None):
    """The way into `finish` for every caller: the locks, the review facts, one transaction, then the notice.

    `authorize(conn)` returns role, actor and generation. `admit(conn)` runs first in the transaction, `words` in `finish`."""
    import thread_duties
    import thread_finish_notice
    import thread_leads as leads
    import thread_registry as registry

    identity = intent.get("thread_id")
    if authorize is None:
        def authorize(conn):
            return ledger._authorize(conn, "thread.finish", auth)

    def scope(conn):
        role, actor, generation = authorize(conn)
        sources = registry.thread_source_ids(conn, identity)
        return ({"role": role, "actor": actor, "generation": generation}, leads.current_lead(conn, identity),
                sources, thread_work.assignments(conn, sources, "report"))

    if not isinstance(identity, str):
        raise ValueError("thread_id_invalid")
    sessions = getattr(ledger.server, "sessions", None)
    assets = getattr(getattr(ledger.server, "notify", None), "report_assets", None)
    if ledger.filing is not None:
        await ledger.filing.tick()  # A final that has arrived is credited before anything passes to the desk.
    bound = await ledger.store.read_feature(scope)
    finished = []

    def commit(conn):
        import thread_staffing

        # Exit the ledger transaction before releasing the question reservation,
        # just as the rolling review caller does for its own finish.
        with ExitStack() as readers, conn:
            conn.execute("BEGIN IMMEDIATE")
            task = thread_staffing.open_task(conn, identity) if bound[0]["role"] == "desk" else None
            if task and thread_staffing.DONE in thread_staffing._causes(task):
                reserve_discussion(readers, ledger)
            if admit:
                admit(conn)
            if scope(conn) != bound:
                raise ValueError("thread_revision_conflict")
            before = _latest_state(conn, identity)
            result = finish(conn, ledger, intent, bound[0], facts, words=words)
            if bound[0]["role"] != "operator" and "duties" in result:
                thread_finish_notice.record(conn, ledger, result, before, bound[0]["actor"], bound[0]["generation"], finished)
            return result

    async with AsyncExitStack() as stack:
        if bound[1] and sessions is not None:
            await stack.enter_async_context(sessions._lifecycle_lock(*sessions.split(bound[1]["stream_id"])))
        facts = await thread_duties.review_facts(stack, assets, *bound[2:])
        result = await ledger.write(commit, settle_on_cancel=True)
    for notice in finished:
        thread_finish_notice.announce(ledger, notice)
    # Only the write that finished the thread returns the transferred duties.
    if "duties" in result:
        await ledger._notify_origins([])
    return result


class _Over(Exception):
    pass


async def repeat(ledger, intent):
    """Try a finish again that had to wait. `intent` is what its task stored, with the actor verified then.

    A thread that changed since raises `thread_revision_conflict`. That is for the desk to decide again. None means
    that the finish was withdrawn or replaced by another one after the task was read."""
    actor = intent["actor"]

    def admit(conn):
        if waiting(conn, intent["thread_id"]) != intent:
            raise _Over

    try:
        return await close(ledger, intent, None, admit=admit,
                           authorize=lambda conn: (actor["role"], actor["actor"], actor["generation"]))
    except _Over:
        return None
