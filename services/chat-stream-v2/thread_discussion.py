"""Identity of the exchange awaiting the desk, separate from work and recap activity."""

from datetime import timedelta
import json

import thread_review as review
import thread_status as status
import thread_status_enforcement as coverage
import thread_tags as tags

INTERVAL = timedelta(hours=1)
INPUTS = (*coverage.INPUT_KINDS, "answer")


def cards(conn, ledger, identity):
    """Consult the question store even before the separate answer filing pass."""
    import thread_work
    from thread_registry import thread_source_ids

    if not ledger.questions_path:
        return
    sources = thread_source_ids(conn, identity)
    mapping = thread_work.assignments(conn, sources, "question")
    origins = set(sources) | {source for source, _ in mapping}
    tagged = {r[0] for r in conn.execute("""SELECT subject_id FROM v2_thread_tags WHERE subject_kind='question'
        AND target_kind='thread' AND target_id IN (SELECT value FROM json_each(?)) AND retired_at IS NULL""",
        (json.dumps(list(sources)),))}
    with tags.open_questions(ledger.questions_path) as db:
        # Match the two partial origin indexes. A card may also be tagged here,
        # so return it once even when both lookups find it.
        for row in db.execute("""SELECT * FROM agent_questions INDEXED BY idx_pending_thread_questions
                WHERE state IN ('open','answered') AND origin_thread_id IS NOT NULL
                AND origin_thread_id IN (SELECT value FROM json_each(:origins))
                UNION SELECT * FROM agent_questions INDEXED BY idx_consumed_report_card
                WHERE state='consumed' AND origin_thread_id IS NOT NULL
                AND origin_thread_id IN (SELECT value FROM json_each(:origins))
                UNION SELECT * FROM agent_questions
                WHERE question_id IN (SELECT value FROM json_each(:tagged))""",
                {"origins": json.dumps(list(origins)), "tagged": json.dumps(list(tagged))}):
            origin, key = row["origin_thread_id"], row["question_id"]
            if origin and mapping.get((origin, "question:" + key), origin) not in sources:
                continue
            yield row


def answers(conn, ledger, identity):
    for row in cards(conn, ledger, identity):
        entry = tags.answer_entry(row)
        if entry and entry.author == "operator" and entry.verified_answer:
            yield row["question_id"]


def _filed_answer(conn, ledger, identity, actor, sources, key):
    """An answer can stay filed on its original thread after a merge."""
    from thread_ledger import _entry_out

    row = conn.execute("""SELECT e.* FROM v2_thread_tags t JOIN v2_thread_entries e
        USING(subject_kind,subject_stream,subject_id)
        WHERE t.target_kind='thread' AND t.target_id IN (SELECT value FROM json_each(?)) AND t.retired_at IS NULL
        AND t.subject_kind='answer' AND t.subject_stream='' AND t.subject_id=?""", (sources, key)).fetchone()
    return row and status._resolve_row(conn, ledger, identity, actor, _entry_out(row), strict=True)


def ordered(conn, ledger, identity, actor, *, check_filing=True):
    """One order per physical source. Never use tag arrival or a lexical ID to order ties."""
    from thread_remaining import _activity_rows

    admitted = set(answers(conn, ledger, identity)) if check_filing else set()
    groups = {}
    for row in _activity_rows(conn, ledger, identity, actor, operator_only=True):
        at = tags.instant(row["happened_at"])
        if row["subject_kind"] == "answer":
            with tags.open_questions(ledger.questions_path) as db:
                entry = tags.answer_entry(tags.question_row(db, row["subject_id"]))
                if not entry or not entry.verified_answer:
                    continue
            admitted.discard(row["subject_id"])
            place = ("answers", tags.timestamp(at))
        else:
            place = status._input_position(conn, row)
        if not place:
            raise ValueError("thread_input_unavailable")
        key = [*(row[name] for name in status.SOURCE_FIELDS), *place]
        groups.setdefault(place[0], []).append((at, key))
    if admitted:
        from thread_registry import thread_source_ids
        sources = json.dumps(thread_source_ids(conn, identity))
        for key in admitted:
            filed = _filed_answer(conn, ledger, identity, actor, sources, key)
            if not filed:
                raise ValueError("thread_revision_conflict")
            at = tags.instant(filed["happened_at"])
            groups.setdefault("answers", []).append((at, ["answer", "", key, "answers", tags.timestamp(at)]))
    for group in groups.values():
        group.sort(key=lambda item: item[1][-1], reverse=True)
    return groups


def latest(conn, ledger, identity, actor):
    return newest(ordered(conn, ledger, identity, actor))


def clock(conn, ledger, identity, actor):
    """The latest operator input, or the last opening of a thread the operator never wrote in."""
    said, key = latest(conn, ledger, identity, actor)
    if key:
        return said, key
    row = conn.execute("""SELECT sequence,created_at FROM v2_thread_events WHERE thread_id=?
        AND operation IN ('opened','reopened','merge_undo_open') ORDER BY sequence DESC LIMIT 1""", (identity,)).fetchone()
    if not row:
        return None, None
    return tags.instant(row["created_at"]), ["thread_event", "", str(row["sequence"]), "events", row["sequence"]]


def unfiled(conn, ledger, identity, actor, now):
    """Verified operator answers the thread has yet to file, once an hour passed after them. None when in doubt."""
    from thread_registry import thread_source_ids

    # Look up only the card's own filed entry. The preliminary reader may lack
    # archived chat history, which says nothing about whether a card was filed.
    try:
        sources = json.dumps(thread_source_ids(conn, identity))
        waiting = []
        for card in cards(conn, ledger, identity):
            entry = tags.answer_entry(card)
            if (not entry or entry.author != "operator" or not entry.verified_answer
                    or tags.instant(entry.happened_at) + INTERVAL > now):
                continue
            if not _filed_answer(conn, ledger, identity, actor, sources, card["question_id"]):
                waiting.append(card["question_id"])
        return sorted(waiting)
    except status.SOURCE_ERRORS:
        return None


def newest(groups):
    if not groups:
        return None, None
    first = max((items[0] for items in groups.values()), key=lambda item: item[0])
    tied_stores = sum(items[0][0] == first[0] for items in groups.values()) > 1
    cards = groups.get("answers", [])
    if tied_stores or (len(cards) > 1 and cards[0][0] == cards[1][0] == first[0]):
        raise ValueError("thread_input_order_unknown")
    return first


def remember_hold(conn, ledger, identity):
    """A hold is ordered after messages already admitted, even when their tags have yet to arrive."""
    frontier = status._frontier(conn)
    conn.execute("""INSERT INTO v2_thread_review_jobs(thread_id,hold_frontier) VALUES (?,?)
        ON CONFLICT(thread_id) DO UPDATE SET hold_frontier=excluded.hold_frontier""",
        (identity, json.dumps(dict(at=tags.timestamp(), frontier=frontier, answers=list(answers(conn, ledger, identity))))))


def filed(conn, identity, entry):
    """Called in the tag transaction, including after a restart or a delayed answer."""
    kind, stream, key = entry.subject
    if (kind not in INPUTS or entry.author != "operator" or review.TEST_CHAT.match(stream)
            or entry.missing or kind == "answer" and not entry.verified_answer):
        return
    row = conn.execute("""SELECT r.saved_at,r.keep_open_until,j.hold_frontier,j.deadline FROM v2_thread_reviews r
        LEFT JOIN v2_thread_review_jobs j USING(thread_id) WHERE r.thread_id=? AND r.keep_open=1""",
        (identity,)).fetchone()
    if not row:
        return
    held = json.loads(row["hold_frontier"] or "{}")
    frontier = held.get("frontier")
    if kind != "answer" and frontier:
        place = status._input_position(conn, dict(subject_kind=kind, subject_stream=stream, subject_id=key,
                                                  pointer=entry.pointer))
        if not place or place[1] <= frontier[place[0]]:
            return
    elif kind == "answer" and "answers" in held:
        if key in held["answers"]:
            return
    elif tags.instant(entry.happened_at) <= tags.instant(held.get("at", row["saved_at"])):
        return
    conn.execute("UPDATE v2_thread_reviews SET keep_open=0,keep_open_until=NULL WHERE thread_id=?", (identity,))
    released(conn, identity, new_input=True)
    if row["keep_open_until"] and row["deadline"] == row["keep_open_until"]:
        from thread_review_events import schedule
        schedule(conn, identity)


def released(conn, identity, *, new_input=False):
    conn.execute("""UPDATE v2_thread_review_jobs SET hold_frontier=NULL,
        early_input=CASE WHEN ? THEN NULL ELSE early_input END,
        task_due_at=CASE WHEN finish_intent IS NULL THEN NULL ELSE task_due_at END WHERE thread_id=?""", (new_input, identity))


def require_admission(conn, identity):
    from thread_lifecycle import input_in_flight

    if input_in_flight(conn, identity, strict=True):
        raise ValueError("thread_revision_conflict")


def judged(row, key):
    """Only an assessment made under the discussion-only rule settles this input."""
    saved = json.loads(row["judgment"] or "{}") if row else {}
    return saved.get("discussion_only") and saved["input"] == key


def decision(conn, identity, key, reason, *, dated=False):
    """Keep the judgment when a staffing request shares or replaces the same task."""
    from thread_staffing import DONE, _causes, _drop, open_task

    task = open_task(conn, identity)
    cause = task and _causes(task).get(DONE)
    if not cause:
        return
    require_admission(conn, identity)
    if cause.get("input") != key or not key:
        raise ValueError("thread_revision_conflict")
    # Only an open duty named in this assessment can justify another completion for this input.
    named = {word.strip(".,:;()") for word in reason.split()}
    owed = [row[0] for row in conn.execute("""SELECT p.owed_id FROM v2_promise_threads p
        JOIN v2_assistant_owed o USING(owed_id) WHERE p.thread_id=? AND o.state='open'""", (identity,))
        if row[0] in named]
    saved = dict(input=key, reason=reason, owed=owed, at=tags.timestamp(), discussion_only=True, dated=dated)
    conn.execute("UPDATE v2_thread_review_jobs SET judgment=?,early_input=NULL WHERE thread_id=?",
                 (json.dumps(saved), identity))
    _drop(conn, task, DONE, kind="reviewed", input=key, reason=reason)


def completion(conn, ledger, identity, actor, source):
    from thread_review_events import job
    from thread_staffing import DONE, require_task

    _, key = latest(conn, ledger, identity, actor)
    if not key:
        return
    require_admission(conn, identity)
    row = job(conn, identity)
    subject = list(status._source_identity(source))
    if subject[0] != "publication" and subject != key[:3]:
        # A merged thread's answer can count here without being usable for a new fact.
        current = tuple(key[:3])
        if status.resolve_source(conn, ledger, identity, actor, current, own=True):
            raise status.StaleCompletion(current)
        raise ValueError("thread_revision_conflict")
    if judged(row, key):
        decision = json.loads(row["judgment"] or "{}")
        if not decision.get("owed") or subject[0] != "publication":
            return
        receipt = conn.execute("""SELECT a.receipt FROM v2_promise_actions a
            JOIN v2_assistant_composite_publications p
              ON p.publication_key=a.publication_key AND p.event_id=a.event_id
            WHERE a.thread_id=? AND a.stream_id=? AND p.stream_id=? AND p.publication_key=?
              AND p.created_at>? AND p.merged_into_event_id IS NULL""",
            (identity, ledger.composite_stream, *subject[1:], decision["at"])).fetchone()
        if not receipt or not set(json.loads(receipt[0]).get("closed_owed_ids", [])).intersection(decision["owed"]):
            return
        decision["owed"] = []
        conn.execute("UPDATE v2_thread_review_jobs SET judgment=? WHERE thread_id=?", (json.dumps(decision), identity))
    elif subject != key[:3]:
        return
    if review._kept_open(review._record(conn, identity)):
        conn.execute("""UPDATE v2_thread_review_jobs SET early_input=?,
            task_due_at=CASE WHEN finish_intent IS NULL THEN NULL ELSE task_due_at END WHERE thread_id=?""",
            (json.dumps(key), identity))
    else:
        require_task(conn, identity, DONE, input=key, early=True)


def subject_of(source):
    return tuple(source[name] for name in status.SOURCE_FIELDS)


def covered(history, groups):
    """Return the latest actual input with a sourced handoff, irrespective of later build reports."""
    sources = {subject_of(f["source"]): f for f in history
               if f["kind"] == "progress" and f["source"]}
    candidates = []
    for group in groups.values():
        for at, key in group:
            if tuple(key[:3]) in sources:
                candidates.append((at, key, sources[tuple(key[:3])]))
                break
    return max(candidates, key=lambda item: item[0], default=None)


def through(record, source, groups):
    if not record:
        return False
    at, key, _ = record
    subject = subject_of(source)
    for group in groups.values():
        for stamp, other in group:
            if tuple(other[:3]) == subject:
                if other == key:
                    return True
                return other[-1] < key[-1] if key[-2] == other[-2] else stamp < at
    return False


def uncovered(conn, ledger, identity, stream, history):
    """One reminder group per covered input. A prior question cannot cover a new exchange."""
    groups = ordered(conn, ledger, identity, stream)
    at, key = newest(groups)
    if not key or key[0] == "answer":
        return {}
    objective, *_ = status._fold(history)
    if objective and objective["source"] and subject_of(objective["source"]) == tuple(key[:3]):
        return {}
    last = covered(history, groups)
    if last and last[1] == key:
        return {}
    if any(card["state"] == "open" and tags.instant(card["created_at"]) >= at
           for card in cards(conn, ledger, identity)):
        return {}
    group = json.dumps(last[1] if last else None, separators=(",", ":"))
    return {f"exchange:{group}": dict(zip(status.SOURCE_FIELDS, key[:3]), happened_at=tags.timestamp(at))}
