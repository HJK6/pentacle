"""Desk placement and operator decisions share the ledger's lifecycle transaction.

A proposal is a scoped agent_question.v1. Its immutable evidence and answer live
beside the state event so that neither can commit alone. No second push/outbox
question is created. Ordinary asks still belong to Notify.
"""

from contextlib import AsyncExitStack, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import sqlite3

from _shared.notifications_store import InvalidNotification, _normalize_agent_question_answer
from _shared.question_card import QUESTION_SKIP_TEXT, validate_question_card
import thread_direct
import thread_direct_answers
import thread_duties
import thread_finish_notice
import thread_home
import thread_leads
import thread_lifecycle as lifecycle
import thread_organization as organization
import thread_promises
import thread_public_append
import thread_record
import thread_registry as registry
import thread_replace
import thread_review as review
import thread_review_events as events
import thread_status as status
import thread_status_enforcement as coverage
import thread_tags as tags
import thread_work

ANSWER = "thread.review.answer"
INVALID = "thread_review_invalid"
STALE = "thread_revision_conflict"
ENDS = ("finish", "close")
KINDS = {"close": {"show_first_message_id"}, "finish": set(),
         "defer": {"due_at"}, "merge": {"survivor_id", "expected_survivor_revision"},
         "open": set(), "question": set()}
OPTIONAL = {"defer": {"return_event"}, "finish": {"ruling_message_id"}}
REVIEW_FIELDS = {"kind", "reason"}.union(*KINDS.values(), *OPTIONAL.values())
PREVIEW_CONFLICTS = {"places", "review", "next_check", "keep_open", "keep_open_until"}


def digest(value):
    return hashlib.sha256(status._json(value).encode()).hexdigest()


def waiting(conn, ledger, identity):
    sources = registry.thread_source_ids(conn, identity)
    if organization.waiting(conn, identity, ledger.questions_path):
        return True
    with tags.open_questions(ledger.questions_path) as db:
        return any(row["state"] == "open" for _, _, row in thread_work.question_work(conn, db, sources))


def _question_ids(conn, ledger, identities):
    """Batch the same origin and work-tag resolution that precedes prompt.status."""
    result = {identity: [] for identity in identities}
    with tags.open_questions(ledger.questions_path) as db:
        for key, origin in db.execute("""SELECT question_id,origin_thread_id FROM agent_questions
                WHERE state='open' AND (snoozed_until IS NULL OR snoozed_until<=?) ORDER BY created_at,question_id""",
                (tags.timestamp(),)):
            if origin:
                if thread_home.protected(conn, origin) or thread_direct.audience(conn, origin) is not None:
                    continue
                owner, _ = thread_work.owner(conn, origin, "question:" + key)
                owners = [owner]
            else:
                owners = [row[0] for row in conn.execute("""SELECT target_id FROM v2_thread_tags
                    WHERE subject_kind='question' AND subject_id=? AND subject_stream='' AND retired_at IS NULL
                    AND target_kind='thread' ORDER BY id""", (key,))]
            for owner in owners:
                canonical = registry.canonical_thread_id(conn, owner)
                if canonical in result:
                    result[canonical].append(key)
                    break
    return result


def _facts(conn, ledger, identity):
    row = events.job(conn, identity)
    record = review._record(conn, identity)
    return [registry.state(conn, identity, ledger.questions_path), review._position(conn, identity),
            row and (row["version"], row["show_first"], row["question_needed"], row["feedback"]),
            record and tuple(record[key] for key in ("filing_position", "places_json", "keep_open",
                "keep_open_until", "next_check", "actor", "generation"))]


def _version(conn, ledger, identity, intent, desk):
    # Rewording the reason alone cannot revive a dismissed suggestion.
    terms = {key: value for key, value in intent.items() if key != "reason"}
    target = intent.get("survivor_id")
    return digest([identity, terms, desk, _facts(conn, ledger, identity), target and _facts(conn, ledger, target)])


def _versions(conn, ledger, identity, intent, desk):
    """The version of a suggestion, and any other one it may be stored under. A merge can name its survivor in the form
    of before the last update or in the one of now. It is the same suggestion."""
    if intent["kind"] != "merge":
        return [_version(conn, ledger, identity, intent, desk)]
    return [_version(conn, ledger, identity, {**intent, "expected_survivor_revision": form(
        conn, intent["survivor_id"], ledger.questions_path)}, desk) for form in (registry.state, registry.revision)]


def _hold(conn, ledger, identity, record):
    return {"revision": digest(["hold", identity, record["saved_at"], _facts(conn, ledger, identity)]),
            "until": record["keep_open_until"]}


def _question(conn, identity, suggestion, dismissed):
    intent = suggestion["intent"]
    kind = intent["kind"]
    reason = intent["reason"]
    label, title = "Close thread", "Close this thread?"
    extra = {}
    if kind == "merge":
        extra["preview"] = suggestion["preview"]
        label, title = "Merge threads", f"Merge into {extra['preview']['survivor_title']}?"
    elif kind == "defer":
        extra["due_at"] = intent["due_at"]
        label, title = "Defer thread", f"Return on {intent['due_at']}?"
    # A card outlives the update to this version. An answer that was given before it does not.
    revision = digest([suggestion["version"], suggestion["created_at"], reason, dismissed, *lifecycle.later_words(conn, [""])])
    qid, nid = "q-" + revision, "n-" + revision
    actor, generation = suggestion["desk"]
    options = [{"value": "approve", "label": label}, {"value": "not_now", "label": "Not now"},
               {"value": "keep_open", "label": "Keep open"}]
    card = validate_question_card({"kind": "decision", "v": 1}, response_mode="single_choice", options=options)
    envelope = dict(schema_version=1, question_id=qid, dedup_key=nid, producer_stream_id=actor,
                    producer_session_generation=generation, title=title, body=reason,
                    response_mode="single_choice", options=options, allow_custom=True, card=card)
    question = dict(question_id=qid, notification_id=nid, state="open", origin_thread_id=identity,
                    current_thread_id=identity, producer_stream_id=actor, created_at=suggestion["created_at"],
                    envelope=envelope)
    return dict(kind=kind, revision=revision, reason=reason, dismissed=bool(dismissed), question=question, **extra)


def _current(conn, ledger, identity, row):
    if not row or not row["suggestion"] or review._kept_open(review._record(conn, identity)):
        return
    saved = json.loads(row["suggestion"])
    intent, desk = saved["intent"], events.binding(conn, ledger)
    if saved["version"] not in _versions(conn, ledger, identity, intent, desk):
        return
    if intent["kind"] == "defer" and tags.instant(intent["due_at"]) <= datetime.now(timezone.utc):
        return
    try:
        if _validate(conn, ledger, identity, intent, desk, None) != saved["preview"]:
            return
    except status.SOURCE_ERRORS:
        return
    return _question(conn, identity, saved, row["dismissed"])


def _recap_sources(conn, ledger, identity, actor, facts):
    from thread_ledger import timeline_key
    from thread_milestones import _visible

    # A saved reference is evidence only while it still resolves, in this
    # thread and for this operator. Status-only Home access cannot authorize a fold.
    expected = [item["source"] for item in facts if item["source"]]
    subjects = {tuple(source[k] for k in status.SOURCE_FIELDS) for source in expected}
    rows = status._rows(conn, identity, actor, subjects=list(subjects), own=True)
    resolved = {}
    for row in rows:
        if not _visible(conn, row, actor):
            return
        source = status._resolve_row(conn, ledger, identity, actor, row, strict=True)
        if source is None:
            return
        resolved[tuple(source[k] for k in status.SOURCE_FIELDS)] = source
    if any(resolved.get(tuple(source[k] for k in status.SOURCE_FIELDS)) != source for source in expected):
        return
    messages = (*coverage.INPUT_KINDS, "publication", "direct_reply")
    return sorted((source for source in resolved.values() if source["subject_kind"] in messages), key=timeline_key)


def _recap(conn, ledger, identity, actor):
    from thread_remaining import _activity_rows, _last_substantive, _scan

    job = events.job(conn, identity)
    if (not job or job["dirty"] or job["retry_at"] or job["waiting_for_idle"]
            or job["question_needed"] or job["feedback"] or not events.visible(conn, ledger, identity)):
        return
    history, _ = status._history(conn, identity)
    _, _, decisions, replaced, progress = status._fold(history)
    if not progress or "result" not in progress:
        return
    # A check or idea can replace a decision without becoming an active
    # decision itself. Its predecessor's progress cannot describe that change.
    if replaced and any(fact["sequence"] > progress["sequence"] and fact.get("supersedes") in decisions
                        for fact in history):
        return
    status._preview_text(progress)
    # The quiet clock is about conversation, never the time of a progress save.
    # Rows already settled before upgrade carry no explicit check time.
    checked = datetime.now(timezone.utc)
    if job["recap_checked_at"]:
        checked = max(checked, tags.instant(job["recap_checked_at"]))
    latest = _last_substantive(conn, identity, _activity_rows(conn, ledger, identity, actor))
    if latest is None or latest + review.QUIET > checked:
        return
    missing, awaiting = _scan(conn, ledger, identity, actor, history)
    if missing or awaiting or coverage.pending(
            conn, ledger, identity, actor, history, strict=True, limit=1):
        return
    active = [fact for seq, fact in decisions.items() if seq not in replaced and fact["kind"] == "decision"]
    sources = _recap_sources(conn, ledger, identity, actor, [*active, progress])
    if not sources:
        return
    # Preserve outstanding replies and snoozed or undelivered cards, including merged origins.
    lifecycle.check_close(conn, identity, ledger.questions_path, None)
    result = dict(summary=progress["result"], owner=progress["owner"], next=progress["next"], sources=sources)
    return dict(result, revision=digest([identity, result]))


def project(conn, ledger, items, auth, *, include_recap=False):
    """Optional projection. A missing authority or unreadable source never creates a choice."""
    if not events.enabled(conn):
        return
    try:
        actor = thread_record.operator(ledger, auth)
        # The ordinary overview already filtered protected Home rows.
        private = {row[0] for row in conn.execute("SELECT thread_id FROM v2_thread_direct_starts")}
        visible = {item["thread_id"]: item for item in items
                   if item.get("canonical_thread_id") == item.get("thread_id") and item.get("state") != "parked"
                   and item["thread_id"] not in private}
        if not visible:
            return
        ids = _question_ids(conn, ledger, visible)
        keys = (json.dumps(list(visible)),)
        reviews = {row["thread_id"]: row for row in conn.execute(
            "SELECT * FROM v2_thread_reviews WHERE thread_id IN (SELECT value FROM json_each(?))", keys)}
        proposals = {row["thread_id"]: row for row in conn.execute(
            """SELECT * FROM v2_thread_review_jobs WHERE suggestion IS NOT NULL
                AND thread_id IN (SELECT value FROM json_each(?))""", keys)}
    except status.SOURCE_ERRORS:
        return
    for identity, item in visible.items():
        item["rolling"] = data = {"question_ids": ids[identity]}
        if item["state"] == "open":
            try:
                record = reviews.get(identity)
                if review._kept_open(record):
                    data["hold"] = _hold(conn, ledger, identity, record)
                elif not ids[identity] and not item.get("waiting") and not item.get("waiting_for_operator"):
                    if proposal := _current(conn, ledger, identity, proposals.get(identity)):
                        data["proposal"] = proposal
                    elif include_recap and not item.get("held"):
                        recap = _recap(conn, ledger, identity, actor)
                        if recap and thread_record.operator(ledger, auth) == actor:
                            data["recap"] = recap
            except status.SOURCE_ERRORS:
                continue


def _field_problems(extra, known, prefix):
    # Even a key can contain private text. Render names only from the schema.
    names = sorted(name for name in known if name in extra)
    problems = [f"{prefix} {', '.join(names)}."] if names else []
    if extra - known:
        problems.append("The review has fields that are not allowed.")
    return problems


def _intent(raw):
    if not isinstance(raw, dict):
        raise ValueError(f"{INVALID}: Supply one review object with kind and reason.")
    if "kind" not in raw:
        raise ValueError(f"{INVALID}: The review is missing kind.")
    kind = raw["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError(f"{INVALID}: Choose a review kind from {', '.join(sorted(KINDS))}.")
    required = {"kind", "reason"} | KINDS[kind]
    allowed = required | OPTIONAL.get(kind, set())
    problems = []
    if missing := required - raw.keys():
        problems.append(f"The {kind} review is missing {', '.join(sorted(missing))}.")
    if extra := raw.keys() - allowed:
        problems.extend(_field_problems(extra, REVIEW_FIELDS, f"The {kind} review does not allow"))
    if problems:
        raise ValueError(f"{INVALID}: {' '.join(problems)}")
    for field in required:
        status._text(raw[field])
    intent = dict(raw)
    if kind == "defer":
        intent["due_at"] = review._time(raw["due_at"])
        if tags.instant(intent["due_at"]) <= datetime.now(timezone.utc):
            raise ValueError("thread_return_date_invalid")
    return intent


def require_preview(conn, ledger, identity, reference, actor):
    if (not isinstance(reference, str) or not reference.strip() or
            not organization._operator_reference(conn, ledger, reference, actor, thread_id=identity)):
        raise ValueError("thread_show_first_source_required")
    row = events.job(conn, identity)
    if not row or row["show_first"] != reference:
        events.changed(conn, identity, "show_first")
        conn.execute("UPDATE v2_thread_review_jobs SET show_first=? WHERE thread_id=?", (reference, identity))


def _ready(conn, ledger, identity, actor, report_error, *, consent=False):
    """The visible preview and its commit use the same strict checks, for both merge sides."""
    if not coverage.scoped(conn, ledger, identity, ("open",)) or not coverage.activation(conn):
        raise ValueError(coverage.UNAVAILABLE)
    thread_replace.guard(conn, identity)
    sources = thread_public_append.desk_cleanup_sources(conn, ledger, identity)
    events.guard_home(conn, ledger, sources)
    for source in sources:
        lifecycle.check_pending(conn, ledger.composite_stream, source)
        if conn.execute("""SELECT 1 FROM v2_chat_send_fences WHERE thread_id=?
                UNION ALL SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=?""", (source, source)).fetchone():
            raise ValueError("thread_pending_reply")
    if report_error:
        raise ValueError(report_error)
    lead = thread_leads.current_lead(conn, identity)
    if any(not row["origin_thread_id"] for row in thread_direct_answers.pending(conn, ledger.questions_path, lead)):
        raise ValueError("thread_question_pending")
    thread_promises.guard_close(conn, ledger.composite_stream, identity)
    review.guard_close(conn, ledger, identity, actor, consent=consent)


def _validate(conn, ledger, identity, intent, desk, report_error):
    actor, _ = desk
    kind = intent["kind"]
    row = events.job(conn, identity)
    if kind in ENDS:
        # What still waits passes to the desk with the finish. Only a change of the agent comes first.
        thread_replace.guard(conn, identity, deciding=True)
        thread_public_append.desk_cleanup_sources(conn, ledger, identity)
    else:
        _ready(conn, ledger, identity, actor, report_error, consent=kind == "defer")
    if kind == "close":
        if (intent["show_first_message_id"] != row["show_first"]
                or not organization._operator_reference(conn, ledger, row["show_first"], actor, thread_id=identity)):
            raise ValueError("thread_show_first_source_required")
    if kind == "defer":
        plan = lifecycle._return(conn, ledger.composite_stream, identity, intent)
        if "return_event" in intent and not plan["observable"]:
            raise ValueError("thread_return_required")
    if kind == "merge":
        target = intent["survivor_id"]
        _ready(conn, ledger, target, actor, report_error)
        plan = lifecycle._merge_plan(conn, ledger.composite_stream, identity, target, ledger.questions_path)
        if intent["expected_survivor_revision"] not in (plan["expected_survivor_revision"],
                                                        registry.state(conn, target, ledger.questions_path)):
            raise ValueError(STALE)
        thread_public_append.guard_unfiled_merge(conn, identity)
        thread_record.guard_merge(conn, ledger, identity, target)
        return dict(survivor_id=target, survivor_title=registry._show(conn, ledger.composite_stream, target)["title"],
                    link_count=len(plan["links"]), released_lead=plan["released_lead"])


def _finish(conn, ledger, identity, intent, desk, facts, finished, *, operator=None, key=None, answer=None, prior=None):
    """The one finish, for the desk's own decision or for a preview that the operator approved with `answer`.

    `prior` is that same approval as it was stored while it had to wait."""
    actor, generation = desk
    before = thread_finish_notice.latest(conn, identity)
    if prior:
        args = {name: value for name, value in prior.items() if name != "actor"}
    else:
        args = dict(thread_id=identity, reason=intent["reason"],
                    expected_revision=registry.revision(conn, identity, ledger.questions_path))
        if operator:
            args.update(evidence="Operator answer " + key, answer=answer)
        elif "ruling_message_id" in intent:
            args["ruling_message_id"] = intent["ruling_message_id"]
        args["request_id"] = "review-" + digest([key, identity, {name: args[name] for name in args if name != "answer"}])
    who = dict(role="operator" if operator else "desk", actor=operator or actor, generation=None if operator else generation)
    result = lifecycle.finish(conn, ledger, args, who, facts)
    if "duties" in result:
        thread_finish_notice.record(conn, ledger, result, before, actor, generation, finished)
        conn.execute("UPDATE v2_thread_review_jobs SET reason=NULL WHERE thread_id=?", (identity,))
    return result


def _apply(conn, ledger, identity, intent, desk, report_error, *, operator=None, key=None):
    kind = intent["kind"]
    action = "thread." + kind
    args = {name: value for name, value in intent.items() if name not in {"kind", "show_first_message_id"}}
    args.update(thread_id=identity, expected_revision=registry.revision(conn, identity, ledger.questions_path))
    if kind == "merge":
        args["expected_survivor_revision"] = registry.revision(conn, intent["survivor_id"], ledger.questions_path)
    args["request_id"] = "review-" + digest([key, identity, args])
    actor, _ = desk
    registry.request(conn, ledger.composite_stream, action, args, operator, None,
                              questions_path=ledger.questions_path, report_error=report_error,
                              guard=lambda c, thread: review.guard_close(c, ledger, thread, actor))
    if kind == "merge":
        thread_record.guard_merge(conn, ledger, identity, intent["survivor_id"])
    conn.execute("UPDATE v2_thread_review_jobs SET suggestion=NULL,deadline=NULL,reason=NULL WHERE thread_id=?", (identity,))
    return {"merge": "merged", "defer": "deferred"}[kind]


def place(conn, ledger, args, desk, report, finished):
    identity = args["thread_id"]
    intent = _intent(args["review"]) if "review" in args else None
    reference = args.get("show_first_message_id")
    if "show_first_message_id" in args:
        if reference is None:
            raise ValueError(f"{INVALID}: Supply a message ID for show_first_message_id.")
        extra = set(args) - status.TRANSPORT_FIELDS - {
            "thread_id", "expected_revision", "filing_position", "places", "show_first_message_id"}
        if args.get("places"):
            extra.add("places")
        if extra:
            problems = _field_problems(extra, PREVIEW_CONFLICTS, "Do not combine show_first_message_id with")
            raise ValueError(f"{INVALID}: {' '.join(problems)}")
    ordinary = {k: v for k, v in args.items() if k not in ("review", "show_first_message_id")}
    actor, generation = desk
    if intent and ("keep_open" in args or "keep_open_until" in args):
        raise ValueError(f"{INVALID}: A review cannot be sent together with a change to the hold. "
                         "Send them one after the other.")
    if reference is None and not (intent and intent["kind"] in ENDS):
        events.guard_home(conn, ledger, [identity])
    prior = review._record(conn, identity)
    if prior and intent and intent["kind"] == "open" and "next_check" not in ordinary:
        import thread_staffing
        task = thread_staffing.open_task(conn, identity)
        if task and thread_staffing.DONE in thread_staffing._causes(task) and prior["next_check"]:
            ordinary["next_check"] = prior["next_check"]
    result = review.place(conn, ledger, ordinary, "desk", actor, generation, check_only=reference is not None)
    if reference is not None:
        require_preview(conn, ledger, identity, reference, actor)
        return {"thread_id": identity, "show_first_message_id": reference, "text": f"{identity} review required"}
    record = review._record(conn, identity)
    if (not prior or not events.job(conn, identity) or any(prior[k] != record[k] for k in
            ("places_json", "filing_position", "keep_open", "keep_open_until", "actor", "generation"))):
        events.changed(conn, identity, "placed")
    if intent and intent["kind"] == "close":
        require_preview(conn, ledger, identity, intent["show_first_message_id"], actor)
    row = events.job(conn, identity)
    if row["question_needed"] and waiting(conn, ledger, identity):
        events.clear_question(conn, identity)
        row = events.job(conn, identity)
    if intent and row["question_needed"] and intent["kind"] not in {"open", "question", "finish"}:
        raise ValueError("thread_question_required")
    if row["feedback"] and intent and intent["kind"] not in {"open", "finish"}:
        raise ValueError("thread_feedback_pending")
    if intent and intent["kind"] == "open":
        import thread_discussion
        import thread_staffing
        task = thread_staffing.open_task(conn, identity)
        if task and thread_staffing.DONE in thread_staffing._causes(task):
            _, key = thread_discussion.clock(conn, ledger, identity, actor)
            thread_discussion.decision(conn, identity, key, intent["reason"], dated="next_check" in args)
            if row["feedback"] or row["question_needed"]:
                return result
        conn.execute("UPDATE v2_thread_review_jobs SET feedback=NULL WHERE thread_id=?", (identity,))
        events.clear_question(conn, identity)
    if intent and intent["kind"] == "question":
        if not waiting(conn, ledger, identity):
            source = digest([identity, args["expected_revision"], args["filing_position"]])
            conn.execute("UPDATE v2_thread_review_jobs SET question_needed=?,question_source=? WHERE thread_id=?",
                         (intent["reason"], source, identity))
    pending = events.job(conn, identity)
    reason = "question" if pending["question_needed"] else "feedback" if pending["feedback"] else None
    if not reason and {"objective", "home"}.intersection(result["unplaced"]) and review.answered(conn, identity):
        reason = "unplaced"
    if prior and review._kept_open(prior) and not review._kept_open(record) and not intent:
        reason = "released"
    conn.execute("UPDATE v2_thread_review_jobs SET reason=?,dirty=1 WHERE thread_id=?", (reason, identity))
    events.schedule(conn, identity, due_at=intent and intent.get("due_at"))
    if not intent:
        return result
    if intent["kind"] in {"open", "question"}:
        conn.execute("UPDATE v2_thread_review_jobs SET suggestion=NULL WHERE thread_id=?", (identity,))
        return result
    if intent["kind"] == "close" and waiting(conn, ledger, identity):
        raise ValueError("thread_question_pending")  # The apps show one card at a time, and the question comes first.
    preview = _validate(conn, ledger, identity, intent, desk, report)
    if intent["kind"] == "finish":
        ended = _finish(conn, ledger, identity, intent, desk, report, finished)
        waits = ended.get("wait_code")
        result.update(outcome="waiting" if waits else "closed",
                      text=f"{identity} waits ({waits})" if waits else f"{identity} closed",
                      **{key: ended[key] for key in ("duties", "wait_code", "retry_at", "task_id") if key in ended})
        return result
    versions = _versions(conn, ledger, identity, intent, desk)
    previous = json.loads(row["suggestion"]) if row["suggestion"] else None
    unchanged = previous and previous["version"] in versions
    if not unchanged or previous["intent"] != intent:
        saved = dict(version=versions[0], intent=intent, preview=preview, desk=desk, created_at=tags.timestamp())
        conn.execute("""UPDATE v2_thread_review_jobs SET suggestion=?,dismissed=(
            SELECT request_id FROM v2_thread_review_answers WHERE thread_id=?
            AND suggestion_version IN (SELECT value FROM json_each(?))
            AND outcome='dismissed' ORDER BY rowid DESC LIMIT 1) WHERE thread_id=?""",
            (status._json(saved), identity, json.dumps(versions), identity))
    result["outcome"] = "proposed"
    return result


def record_answer(conn, answer):
    """The receipt of an operator's answer. That of an approved close is written by the finish itself, whenever it goes through."""
    conn.execute("""INSERT INTO v2_thread_review_answers
        (request_id,actor,thread_id,digest,question_json,answer_json,outcome,reason,saved_at,suggestion_version)
        VALUES (:request_id,:actor,:thread_id,:digest,:question_json,:answer_json,:outcome,:reason,:saved_at,:version)""",
        dict(answer, saved_at=tags.timestamp()))


def _answer(conn, ledger, args, actor, report, finished, merged):
    fields = {k: v for k, v in args.items() if k not in status.TRANSPORT_FIELDS}
    identity, key = args["thread_id"], args.get("request_id")
    if not isinstance(key, str) or not key.strip() or len(key) > 200 or tags.REASON_CONTROL.search(key):
        raise ValueError(INVALID)
    release = args.get("release_hold") is True
    common = {"thread_id", "revision"}
    if release:
        if set(fields) != common | {"release_hold"}:
            raise ValueError(INVALID)
    elif not (common | {"question_id", "notification_id"} <= fields.keys() <=
              common | {"question_id", "notification_id", "selections", "text"}):
        raise ValueError(INVALID)
    fingerprint = digest(fields)
    receipt = conn.execute("SELECT * FROM v2_thread_review_answers WHERE request_id=?", (key,)).fetchone()
    if receipt:
        if (receipt["actor"], receipt["digest"]) != (actor, fingerprint):
            raise ValueError("thread_review_request_conflict")
        return dict(thread_id=identity, request_id=key, outcome=receipt["outcome"])
    # A repeat is known by its own answer, before the card and the state are looked at, which may have moved since.
    if prior := lifecycle.approval(conn, identity, key):
        if (prior["answer"]["actor"], prior["answer"]["digest"]) != (actor, fingerprint):
            raise ValueError("thread_review_request_conflict")
        ended = _finish(conn, ledger, identity, None, events.binding(conn, ledger), report, finished, operator=actor, prior=prior)
        return ended if "wait_code" in ended else dict(thread_id=identity, request_id=key, outcome="closed")

    def receipt_of(outcome, question, answer, reason, version):
        return dict(request_id=key, actor=actor, thread_id=identity, digest=fingerprint, outcome=outcome, reason=reason,
                    question_json=question and status._json(question), answer_json=status._json(answer), version=version)

    row = events.job(conn, identity)
    if not row or not events.visible(conn, ledger, identity):
        raise ValueError(STALE)
    record = review._record(conn, identity)
    if release:
        if not review._kept_open(record) or args["revision"] != _hold(conn, ledger, identity, record)["revision"]:
            raise ValueError(STALE)
        reason, outcome, question, answer = "Release hold", "released", None, {"release_hold": True}
        conn.execute("UPDATE v2_thread_reviews SET keep_open=0,keep_open_until=NULL WHERE thread_id=?", (identity,))
        import thread_discussion
        thread_discussion.released(conn, identity)
        events.changed(conn, identity, "released")
        events.schedule(conn, identity)
    else:
        card = _current(conn, ledger, identity, row)
        if (not card or card["revision"] != args["revision"]
                or any(args[k] != card["question"][k] for k in ("question_id", "notification_id"))):
            raise ValueError(STALE)
        question, reason = card["question"], card["reason"]
        text = args.get("text")
        if "selections" in args and not isinstance(args["selections"], list):
            raise ValueError(INVALID)
        if text is not None and (not isinstance(text, str) or len(text) > 4000 or text.strip() == QUESTION_SKIP_TEXT):
            raise ValueError(INVALID)
        try:
            answer = _normalize_agent_question_answer(question, {
                "selections": args.get("selections"), "custom_text": text if text and text.strip() else None,
                "actor_class": "direct_operator", "actor_verified": True})
        except InvalidNotification as exc:
            raise ValueError(INVALID) from exc
        saved = json.loads(row["suggestion"])
        intent = _intent(saved["intent"])
        desk = events.binding(conn, ledger)
        preview = _validate(conn, ledger, identity, intent, desk, report)
        if preview != saved["preview"]:
            raise ValueError(STALE)
        if answer.get("custom_text"):
            outcome = "feedback"
            conn.execute("UPDATE v2_thread_review_jobs SET feedback=?,suggestion=NULL WHERE thread_id=?", (key, identity))
            lifecycle.later_word(conn, identity, ledger.questions_path)
            events.changed(conn, identity, outcome)
        elif answer["selections"] == ["not_now"]:
            outcome = "dismissed"
            lifecycle.later_word(conn, identity, ledger.questions_path)
            # The card stays as it is and can still be opened by hand. Only what was approved before is over.
            saved["version"], *_ = _versions(conn, ledger, identity, intent, desk)
            conn.execute("UPDATE v2_thread_review_jobs SET suggestion=?,dismissed=? WHERE thread_id=?",
                         (status._json(saved), key, identity))
        elif answer["selections"] == ["keep_open"]:
            outcome = "held"
            conn.execute("UPDATE v2_thread_reviews SET keep_open=1,keep_open_until=NULL WHERE thread_id=?", (identity,))
            import thread_discussion
            thread_discussion.remember_hold(conn, ledger, identity)
            lifecycle.withdraw(conn, identity)
            lifecycle.later_word(conn, identity, ledger.questions_path)
            conn.execute("UPDATE v2_thread_review_jobs SET suggestion=NULL WHERE thread_id=?", (identity,))
            events.changed(conn, identity, outcome)
            events.schedule(conn, identity)
        elif answer["selections"] == ["approve"]:
            if intent["kind"] == "close":
                ended = _finish(conn, ledger, identity, intent, desk, report, finished, operator=actor, key=key,
                                answer=receipt_of("closed", question, answer, reason, saved["version"]))
                # The answer of a finish that waits is kept with it. The task of the desk repeats both.
                return ended if "wait_code" in ended else dict(thread_id=identity, request_id=key, outcome="closed")
            else:
                outcome = _apply(conn, ledger, identity, intent, desk, report, operator=actor, key=key)
                if outcome == "merged":
                    merged.append(identity)  # Replaying an old receipt must not withdraw a restored thread.
        else:
            raise ValueError(INVALID)
    record_answer(conn, receipt_of(outcome, question, answer, reason, None if release else saved["version"]))
    return dict(thread_id=identity, request_id=key, outcome=outcome)


async def request(ledger, action, args, auth):
    """Fence both assignments and report publication, then pin questions through commit."""
    from thread_ledger import _closing_reports

    identity = args.get("thread_id")
    def scope(conn):
        role, actor, generation = ledger._authorize(conn, action, auth)
        if action == ANSWER:
            if role != "operator" or thread_record.operator(ledger, auth) != actor:
                raise ValueError(review.UNAUTHORIZED)
        elif role != "desk":
            raise ValueError(review.UNAUTHORIZED)
        if not events.enabled(conn):
            raise ValueError("thread_review_disabled")
        status._authorize_read_scope(conn, identity)
        if action == ANSWER:
            row = events.job(conn, identity)
            intent = json.loads(row["suggestion"])["intent"] if row and row["suggestion"] else {}
            waits = (lifecycle.waiting(conn, identity) or {}).get("answer")
            if waits and waits["request_id"] == args.get("request_id"):
                intent = {"kind": "close"}
        else:
            intent = _intent(args["review"]) if "review" in args else {}
        target = intent.get("survivor_id")
        identities = [identity]
        if target:
            status._authorize_read_scope(conn, target)
            identities.append(target)
        sources = [source for item in identities for source in registry.thread_source_ids(conn, item)]
        leads = [thread_leads.current_lead(conn, item) for item in identities]
        return (actor, generation), leads, sources, thread_work.assignments(conn, sources, "report"), intent.get("kind")

    finished = []
    merged = []
    try:
        bound = await ledger.store.read_feature(scope)
        writer, leads, sources, reports, kind = bound
        sessions = getattr(ledger.server, "sessions", None)
        assets = getattr(getattr(ledger.server, "notify", None), "report_assets", None)
        async with AsyncExitStack() as stack:
            if sessions is not None:
                for stream in sorted({lead["stream_id"] for lead in leads if lead}):
                    await stack.enter_async_context(sessions._lifecycle_lock(*sessions.split(stream)))
            if kind in ENDS:
                report = await thread_duties.review_facts(stack, assets, sources, reports)
            else:
                report = await _closing_reports(stack, assets, sources, reports) if assets else None

            def commit(conn):
                with ExitStack() as readers, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if not ledger.questions_path:
                        raise ValueError(coverage.UNAVAILABLE)
                    thread_work._external(readers, ledger.questions_path, True)
                    current = scope(conn)
                    if current != bound:
                        # An identical concurrent request may have just released
                        # the lead. Only the same authenticated receipt can replay.
                        if (action != ANSWER or current[0] != writer or not conn.execute(
                                "SELECT 1 FROM v2_thread_review_answers WHERE request_id=?",
                                (args.get("request_id"),)).fetchone()):
                            raise ValueError(STALE)
                    if action == ANSWER:
                        return _answer(conn, ledger, args, writer[0], report, finished, merged)
                    return place(conn, ledger, args, writer, report, finished)
            result = await ledger.write(commit, settle_on_cancel=True)
    except (sqlite3.Error, OSError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError(coverage.UNAVAILABLE) from exc
    for notice in finished:
        thread_finish_notice.announce(ledger, notice)
    if merged:
        await ledger._notify_origins(thread_id=merged[0])
    else:
        await ledger._notify_origins([])
    if action == ANSWER and "wait_code" in result:
        raise ValueError(result["wait_code"])
    return result
