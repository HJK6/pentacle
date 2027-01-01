"""Find missing next steps from authored facts, without deriving any authority to close."""

from datetime import datetime, timedelta, timezone
from itertools import chain
import json

import thread_leads
import thread_registry
import thread_review as review
import thread_status as status
import thread_status_enforcement as coverage
import thread_tags as tags
import thread_work


def initialize(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(v2_thread_review_jobs)")}
    if "quiet_due" not in columns:
        conn.execute("ALTER TABLE v2_thread_review_jobs ADD COLUMN quiet_due TEXT")
    if "waiting_for_idle" not in columns:
        conn.execute("ALTER TABLE v2_thread_review_jobs ADD COLUMN waiting_for_idle INTEGER NOT NULL DEFAULT 0")
    if "recap_checked_at" not in columns:
        conn.execute("ALTER TABLE v2_thread_review_jobs ADD COLUMN recap_checked_at TEXT")
    if "recap_due" not in columns:
        conn.execute("ALTER TABLE v2_thread_review_jobs ADD COLUMN recap_due TEXT")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_review_recap
        ON v2_thread_review_jobs(recap_due) WHERE recap_due IS NOT NULL""")
    # An idle transition can occur while the process is down.
    if tags.setting(conn, tags.ROLLING) == "on":
        conn.execute("UPDATE v2_thread_review_jobs SET dirty=1 WHERE waiting_for_idle=1")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_review_quiet
        ON v2_thread_review_jobs(quiet_due) WHERE quiet_due IS NOT NULL""")
    # Keep the claim after outbox retention. Removing a resolved item from a
    # bundle must not produce a new reminder for the other items.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_remaining_claims (
        thread_id TEXT, change_key TEXT, notice_id TEXT NOT NULL,
        PRIMARY KEY(thread_id,change_key))""")


def gaps(conn, ledger, identity, actor, history):
    """Only the current visible decisions and processed operator answers since the last progress."""
    return _scan(conn, ledger, identity, actor, history)[0]


def _scan(conn, ledger, identity, actor, history, *, strict=False):
    """Collect missing work and whether a verified answer still awaits delivery."""
    _, _, decisions, replaced, progress = status._fold(history)
    active = [item for seq, item in decisions.items() if seq not in replaced and item["kind"] == "decision"]
    subjects = {tuple(item["source"][key] for key in status.SOURCE_FIELDS)
                for item in [*active, progress] if item and item["source"]}
    resolved = status._resolve_sources(conn, ledger, identity, actor, subjects)

    def verified(item):
        source = item["source"]
        return source and resolved.get(tuple(source[key] for key in status.SOURCE_FIELDS)) == source

    import thread_discussion
    match_source = strict or bool(progress and progress["source"])
    groups = thread_discussion.ordered(conn, ledger, identity, actor, check_filing=strict) if match_source else {}
    inputs = {tuple(key[:3]) for group in groups.values() for _, key in group}
    handoff = thread_discussion.covered(history, groups)
    if strict and any(not verified(item) for item in active):
        raise ValueError(coverage.UNAVAILABLE)
    if progress and progress["source"] and not verified(progress):
        if strict:
            raise ValueError(coverage.UNAVAILABLE)
        # Lost access is not evidence that a previously filed next step is missing.
        return {}, False
    missing = {}
    awaiting_delivery = False
    for item in active:
        if match_source:
            if (handoff and handoff[2]["sequence"] >= item["sequence"]
                    and thread_discussion.through(handoff, item["source"], groups)):
                continue
        # Only the operator's inputs have a place in that order. Any other source goes by the time it was saved.
        placed = match_source and item["source"] and thread_discussion.subject_of(item["source"]) in inputs
        if (placed or not progress or item["saved_at"] > progress["saved_at"]) and verified(item):
            missing["decision:" + str(item["sequence"])] = item["source"]
    rows = status._rows(conn, identity, actor, kinds=("answer",), own=True)
    if rows:
        sources = thread_registry.thread_source_ids(conn, identity)
        with tags.open_questions(ledger.questions_path) as db:
            for row in rows:
                if row["author"] != "operator":
                    continue
                card = tags.question_row(db, row["subject_id"])
                if not card or card["state"] not in ("answered", "consumed"):
                    continue
                if card["state"] == "consumed" and progress:
                    processed = json.loads(card["envelope"]).get("consumed_at") or row["happened_at"]
                    current = (handoff and handoff[2]) if match_source else progress
                    if (current and tags.instant(processed) <= tags.instant(current["saved_at"])
                            and (not match_source or thread_discussion.through(handoff, row, groups))):
                        continue
                origin = card["origin_thread_id"]
                if origin and thread_work.owner(conn, origin, "question:" + row["subject_id"])[0] not in sources:
                    continue
                answer = json.loads(card["answer"] or "{}")
                if answer.get("actor_class") != "direct_operator" or answer.get("actor_verified") is not True:
                    continue
                source = status._resolve_row(conn, ledger, identity, actor, row, strict=True)
                if source and status._matched_source(row, tags.answer_entry(card)):
                    if card["state"] == "answered":
                        awaiting_delivery = True
                    else:
                        missing["answer:" + row["subject_id"]] = source
    return missing, awaiting_delivery


def _acknowledgment(conn, identity, row):
    # A query mark alone may describe a real question. Only ignore a whole,
    # short acknowledgment already classified by the lead.
    if len(row["opening_words"]) >= 160:
        return False
    text = row["opening_words"].casefold().rstrip("!.")
    if text not in {"thanks", "thank you", "ok", "okay", "got it", "understood"}:
        return False
    return conn.execute(f"""SELECT 1 FROM {coverage.TABLE} WHERE thread_id=?
        AND {tags.SUBJECT_MATCH} AND classification='query'""",
        (identity, *(row[key] for key in status.SOURCE_FIELDS))).fetchone() is not None


def _activity_rows(conn, ledger, identity, actor, *, operator_only=False):
    """Use filed message time, never tag, retry, save or lane update time."""
    kinds = (*coverage.INPUT_KINDS, "answer")
    if not operator_only:
        kinds += ("direct_reply", "publication")
    for row in status._rows(conn, identity, actor, kinds=kinds, own=True):
        kind = row["subject_kind"]
        if kind in ("direct_reply", "publication"):
            # A custody change affects the recipient, not the time of a proven final.
            binding = conn.execute(f"""SELECT l.lead_stream_id FROM v2_thread_events b
                LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
                LEFT JOIN v2_thread_lead_events l USING(sequence)
                WHERE b.thread_id=? AND b.created_at<=? AND {thread_leads.BINDING_DECISION}
                ORDER BY b.sequence DESC LIMIT 1""", (identity, row["happened_at"])).fetchone()
            if not binding or not binding[0] or row["author"] != binding[0] or row["entry_kind"] != kind:
                continue
            if kind == "publication" and not conn.execute("""SELECT 1 FROM v2_assistant_composite_publications
                    WHERE stream_id=? AND publication_key=?
                    AND json_extract(canonical_payload_json,'$.response_state')='final'""",
                    (row["subject_stream"], row["subject_id"])).fetchone():
                continue
        elif row["author"] != "operator" or review.TEST_CHAT.match(row["subject_stream"]):
            continue
        if status._resolve_row(conn, ledger, identity, actor, row, strict=True):
            yield row


def _last_substantive(conn, identity, rows):
    for row in rows:
        if row["subject_kind"] in coverage.INPUT_KINDS and _acknowledgment(conn, identity, row):
            continue
        return tags.instant(row["happened_at"])


def _snooze(conn, ledger, identity, now):
    # A pending question is not itself a reason to remind. Respect an explicit
    # snooze even when another source in the conversation is incomplete.
    with tags.open_questions(ledger.questions_path) as db:
        for _, _, card in thread_work.question_work(conn, db, thread_registry.thread_source_ids(conn, identity)):
            if card["state"] == "open":
                until = tags.question_row(db, card["question_id"])["snoozed_until"]
                if until and tags.instant(until) > (now or datetime.now(timezone.utc)):
                    return tags.instant(until)


def paused(conn, ledger, identity, *, placement=False):
    from thread_review_events import visible

    return (not visible(conn, ledger, identity, placement=placement)
            or _snooze(conn, ledger, identity, None) is not None)


def reviewable(conn, identity, said, now):
    """After a quiet hour the desk judges the conversation behind these marks."""
    import thread_discussion
    import thread_native

    if not said or said + thread_discussion.INTERVAL > now:
        return ()
    return thread_native.filed_waiting(conn, thread_registry.thread_source_ids(conn, identity)).keys()


def settled(conn, ledger, identity, actor, now, row):
    """Return the operator input key when the desk should assess this discussion.
    Otherwise (None, the next time to look). A source that cannot be read never means that nothing is left."""
    import thread_discussion
    from thread_lifecycle import check_close
    from home_results import guard_close
    from thread_review_events import obligations

    again = now + timedelta(minutes=5)
    try:
        held = review._record(conn, identity)
        if review._kept_open(held, now):
            return None, tags.instant(held["keep_open_until"]) if held["keep_open_until"] else again
        said, key = thread_discussion.clock(conn, ledger, identity, actor)
        if not key:
            return None, again
        early = row and row["early_input"] and json.loads(row["early_input"]) == key
        if not early and thread_discussion.judged(row, key):
            judgment = json.loads(row["judgment"])
            expires = tags.instant(judgment["at"]) + timedelta(hours=6)
            # The desk has named the day with its judgment or after it. An older day only stays as a reminder.
            if held and held["next_check"] and (judgment.get("dated") or held["saved_at"] > judgment["at"]):
                expires = max(expires, tags.instant(held["next_check"]))
            if now < expires:
                return None, min(now + thread_discussion.INTERVAL, expires)
        if not early and said + thread_discussion.INTERVAL > now:
            return None, said + thread_discussion.INTERVAL
        # A busy worker can continue after finish. Only outstanding conversation
        # blocks review. The finish transfers dated promises to the desk.
        thread_discussion.require_admission(conn, identity)
        marks = reviewable(conn, identity, said, now)
        left = obligations(conn, ledger, identity, actor, marks=marks)
        # A point without a place is no open discussion. The desk takes it over with the finish.
        # A missing next step does not hold the question back. The task names it.
        if (any(left[name] for name in ("messages", "delegated", "questions", "hold"))
                or row and (row["feedback"] or row["question_needed"] or row["show_first"])):
            return None, again
        check_close(conn, identity, ledger.questions_path, None, marks=marks)
        guard_close(conn, ledger.composite_stream, identity)
    except status.SOURCE_ERRORS:
        return None, again
    return key, None


def excerpt(text):
    line = " ".join(text.split())
    return json.dumps(line if len(line) <= 280 else line[:135] + " … " + line[-140:], ensure_ascii=False)


def unconfirmed(conn, ledger, identity, *, context=False):
    """What the desk is told it cannot rely on, read as things stand when its task is shown."""
    from thread_review_events import binding

    try:
        actor = binding(conn, ledger)[0]
        history = status._history(conn, identity)[0]
        missing, waiting = _scan(conn, ledger, identity, actor, history, strict=True)
        progress = status._fold(history)[-1] if context else None
    except status.SOURCE_ERRORS:
        return ["What remains there could not be confirmed."]
    words = ["An answer of the operator still waits to reach its agent."] if waiting else []
    if missing:
        s = "" if len(missing) == 1 else "s"
        words.insert(0, f"Its agent has not saved what remains after {len(missing)} decision{s} or answer{s} of the operator.")
    if progress and progress.get("next"):
        words.append(f"Saved next step: {excerpt(progress['next'])}. Owner: {excerpt(progress['owner'])}.")
    elif progress and progress.get("outcome"):
        words.append(f"Saved outcome: {excerpt(progress['outcome'])}.")
    return words


def working(ledger, stream):
    sessions = getattr(ledger.server, "sessions", None)
    if sessions is None:
        return True
    read = getattr(sessions, "live_row", sessions.get)
    return bool((read(stream) or {}).get("working"))


def claims(conn, identity):
    return dict(conn.execute("SELECT change_key,notice_id FROM v2_thread_remaining_claims WHERE thread_id=?",
                             (identity,)))


def required(conn, ledger, identity, actor, kind, cause):
    from thread_review_events import holder

    if kind == "failed" and cause not in claims(conn, identity).values():
        return False
    if paused(conn, ledger, identity):
        return False
    history = status._history(conn, identity)[0]
    missing = gaps(conn, ledger, identity, actor, history)
    if kind == "failed":
        import thread_discussion
        missing.update(thread_discussion.uncovered(conn, ledger, identity, actor, history))
    if kind == "no_lead":
        return not holder(conn, identity) and cause in missing
    return any(key in missing and claim == cause for key, claim in claims(conn, identity).items())


def reconcile(conn, ledger, identity, desk, owner, now):
    """Keep reminder and recap wake times independent of the desk checkpoint."""
    import thread_review_events as events
    import thread_status_reminders as reminders

    def schedule(at=None, *, wait_for_idle=False, recap_due=None):
        conn.execute("""UPDATE v2_thread_review_jobs SET quiet_due=?,waiting_for_idle=?,recap_due=?
                        WHERE thread_id=?""",
                     (tags.timestamp(at) if at else None, wait_for_idle,
                      tags.timestamp(recap_due) if recap_due else None, identity))

    schedule()
    if until := _snooze(conn, ledger, identity, now):
        schedule(until)
        return
    actor = (owner or desk)[0]
    history, _ = status._history(conn, identity)
    missing, awaiting_delivery = _scan(conn, ledger, identity, actor, history)
    claimed = claims(conn, identity)
    failed = set(missing)
    if any(key.startswith("exchange:") for key in claimed):
        import thread_discussion
        failed.update(thread_discussion.uncovered(conn, ledger, identity, actor, history))
    for claim in {claimed[key] for key in failed if key in claimed}:
        if conn.execute("""SELECT 1 FROM v2_outbound_notices WHERE notice_id=?
                AND delivered_at IS NULL AND terminal_at IS NOT NULL""", (claim,)).fetchone():
            events.notice(conn, identity, desk, "failed", claim, "Reminder delivery failed. Read thread due --json.")
    rows = _activity_rows(conn, ledger, identity, actor)
    latest = next(rows, None)
    if latest is None:
        return
    due = tags.instant(latest["happened_at"]) + review.QUIET
    if due > now:
        # An acknowledgment can move the reminder past the recap. Reuse the
        # same activity scan and schedule only a distinct, future refresh.
        recap_due = None
        if any(fact["kind"] == "progress" for fact in history):
            try:
                last = _last_substantive(conn, identity, chain((latest,), rows))
                if last and now < last + review.QUIET < due:
                    recap_due = last + review.QUIET
            except status.SOURCE_ERRORS:
                # Unavailable older evidence must not suppress a reminder.
                pass
        schedule(due, recap_due=recap_due)
        return
    if awaiting_delivery:
        # Filing can precede consumption in the notification store. Delivery
        # or startup recovery may then finish without another ledger event.
        # Double the recovery interval with elapsed time past the quiet
        # deadline. A stalled delivery must not keep a minute timer forever.
        delay = min(timedelta(hours=1), max(timedelta(minutes=1), now - due))
        schedule(now + delay)
    if not owner:
        return  # The staffing task has told the desk, once for the thread and not once per source.
    stream, generation = owner
    items = coverage.pending(conn, ledger, identity, stream, history, unclaimed=True, limit=None, strict=True)
    actionable = bool(items or missing.keys() - claimed.keys())
    if (actionable or awaiting_delivery) and working(ledger, stream):
        # Idle wakes only a deferred job, even without a qualifying final.
        schedule(wait_for_idle=True)
        return
    if not actionable:
        return
    lead = reminders._lead(conn, ledger, stream, generation)
    if lead and lead[0] == identity:
        inputs = reminders._events(conn, stream, lead[1]["created_at"], reminders.INPUT, 1)
        reminders._claim(conn, ledger, identity, stream, generation, items,
                         {"input_event": inputs[0]["event_id"] if inputs else None, "quiet": True},
                         history=history)
