"""Identity of the exchange awaiting the desk, separate from work and recap activity."""

from datetime import timedelta
import json

import thread_review as review
import thread_status as status
import thread_status_enforcement as coverage
import thread_tags as tags

INTERVAL = timedelta(hours=1)
INPUTS = (*coverage.INPUT_KINDS, "answer")


def position(conn, row):
    if row["subject_kind"] != "answer":
        return status._input_position(conn, row)
    # A question has a single immutable answer. Refiling it cannot create a later input.
    first = conn.execute(f"SELECT min(id) FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}",
                         tuple(row[k] for k in status.SOURCE_FIELDS)).fetchone()[0]
    return ("answers", first) if first is not None else None


def latest(conn, ledger, identity, actor):
    """Get the newest verified operator input. Break timestamp ties by admission, never by text or ID."""
    from thread_remaining import _activity_rows

    found = None
    for row in _activity_rows(conn, ledger, identity, actor, operator_only=True):
        at = tags.instant(row["happened_at"])
        if found and at < found[0]:
            break
        if row["subject_kind"] == "answer":
            with tags.open_questions(ledger.questions_path) as db:
                card = tags.question_row(db, row["subject_id"])
                if not card or not json.loads(card["answer"] or "{}").get("actor_verified"):
                    continue
        place = position(conn, row)
        if not place:
            raise ValueError("thread_input_unavailable")
        key = [*(row[name] for name in status.SOURCE_FIELDS), *place]
        if found and found[1][-2] != place[0]:
            # Independent stores have no common sequence. Don't guess across a tie.
            raise ValueError("thread_input_order_unknown")
        if not found or found[1][-1] < place[1]:
            found = at, key
    return found or (None, None)


def remember_hold(conn, identity):
    """A hold is ordered after messages already admitted, even when their tags have yet to arrive."""
    frontier = status._frontier(conn)
    conn.execute("""INSERT INTO v2_thread_review_jobs(thread_id,hold_frontier) VALUES (?,?)
        ON CONFLICT(thread_id) DO UPDATE SET hold_frontier=excluded.hold_frontier""",
        (identity, json.dumps(dict(at=tags.timestamp(), frontier=frontier))))


def filed(conn, identity, entry):
    """Called in the tag transaction, including after a restart or a delayed answer."""
    kind, stream, key = entry.subject
    if (kind not in INPUTS or entry.author != "operator" or review.TEST_CHAT.match(stream)
            or entry.missing or kind == "answer" and not entry.verified_answer):
        return
    row = conn.execute("""SELECT r.saved_at,j.hold_frontier FROM v2_thread_reviews r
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
    elif tags.instant(entry.happened_at) <= tags.instant(held.get("at", row["saved_at"])):
        return
    conn.execute("UPDATE v2_thread_reviews SET keep_open=0,keep_open_until=NULL WHERE thread_id=?", (identity,))
    released(conn, identity, new_input=True)


def released(conn, identity, *, new_input=False):
    conn.execute("""UPDATE v2_thread_review_jobs SET hold_frontier=NULL,
        early_input=CASE WHEN ? THEN NULL ELSE early_input END,
        task_due_at=CASE WHEN finish_intent IS NULL THEN NULL ELSE task_due_at END WHERE thread_id=?""", (new_input, identity))


def require_admission(conn, identity):
    from thread_lifecycle import input_in_flight

    if input_in_flight(conn, identity):
        raise ValueError("thread_revision_conflict")


def judged(row, at, key):
    if not row:
        return False
    if row["judgment"]:
        return json.loads(row["judgment"])["input"] == key
    prior = json.loads(row["task_end"] or "{}")
    if prior.get("kind") not in ("ready", "reviewed"):
        return False
    # Legacy decisions did not store a key. Never wake the desk for old or tied input on upgrade.
    return prior["input"] == key if "input" in prior else at <= tags.instant(prior["at"])


def decision(conn, identity, key, reason):
    """Keep the judgment when a staffing request shares or replaces the same task."""
    from thread_staffing import DONE, _causes, _drop, open_task

    task = open_task(conn, identity)
    cause = task and _causes(task).get(DONE)
    if not cause:
        return
    require_admission(conn, identity)
    if cause.get("input", key) != key or not key:
        raise ValueError("thread_revision_conflict")
    # Only an open duty named in this assessment can justify another completion for this input.
    named = {word.strip(".,:;()") for word in reason.split()}
    owed = [row[0] for row in conn.execute("""SELECT p.owed_id FROM v2_promise_threads p
        JOIN v2_assistant_owed o USING(owed_id) WHERE p.thread_id=? AND o.state='open'""", (identity,))
        if row[0] in named]
    saved = dict(input=key, reason=reason, owed=owed, at=tags.timestamp())
    conn.execute("UPDATE v2_thread_review_jobs SET judgment=?,early_input=NULL WHERE thread_id=?",
                 (json.dumps(saved), identity))
    _drop(conn, task, DONE, kind="reviewed", input=key, reason=reason)


def completion(conn, ledger, identity, actor, source):
    from thread_review_events import job
    from thread_staffing import DONE, require_task

    at, key = latest(conn, ledger, identity, actor)
    if not key:
        return
    require_admission(conn, identity)
    row = job(conn, identity)
    subject = list(status._source_identity(source))
    if judged(row, at, key):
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


def uncovered(conn, ledger, identity, stream, history):
    """One group per last progress save. An active question already explains what is owed."""
    from thread_organization import waiting
    from thread_work import question_work
    from thread_registry import thread_source_ids

    at, key = latest(conn, ledger, identity, stream)
    if not key or key[0] == "answer":
        return {}
    objective, _, _, _, progress = status._fold(history)
    # A kickoff that already saved its objective is not a newly answered exchange on an unrelated turn.
    for fact in (progress, objective):
        source = fact and fact["source"]
        if source and [source[name] for name in status.SOURCE_FIELDS] == key[:3]:
            return {}
    if waiting(conn, identity, ledger.questions_path):
        return {}
    with tags.open_questions(ledger.questions_path) as db:
        if next(question_work(conn, db, thread_source_ids(conn, identity)), None):
            return {}
    group = progress["sequence"] if progress else 0
    return {f"exchange:{group}": dict(zip(status.SOURCE_FIELDS, key[:3]), happened_at=tags.timestamp(at))}
