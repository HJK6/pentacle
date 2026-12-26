"""Optional facts on an already authorized thread ledger page."""

import json
import sqlite3

from _shared.question_card import QUESTION_SKIP_TEXT, validate_question_card
from _shared.work_goals import EPIC_ID, goal_id
from store_work_lanes import WORK_STATES
import thread_assets
import thread_direct
import thread_home
import thread_organization
import thread_record
import thread_registry as registry
import thread_tags as tags
import thread_work

READ_ERRORS = (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, OverflowError)


def _ordinary(conn, ledger, identity):
    if thread_home.protected(conn, identity) or thread_direct.audience(conn, identity) is not None:
        return False
    row = conn.execute(registry.CURRENT + " AND t.thread_id=?",
                       (ledger.composite_stream, identity)).fetchone()
    return bool(row and row["title"] and row["state"] and conn.execute(
        "SELECT count(*) FROM v2_thread_events WHERE thread_id=? AND operation='opened'",
        (identity,)).fetchone()[0] == 1)


def _subject(row):
    return tuple(row[key] for key in ("subject_kind", "subject_stream", "subject_id"))


def _matches(row, entry):
    return (entry is not None and _subject(row) == entry.subject and row["entry_kind"] == entry.kind
            and row["happened_at"] == tags.timestamp(tags.instant(entry.happened_at))
            and row["author"] == entry.author and row["detail"] == entry.detail
            and row["pointer"] == entry.pointer)


def _visible(conn, row, actor, *, status_thread=None, allow_missing=False):
    if not isinstance(row.get("pointer"), dict):
        return False
    for stream in (row["subject_stream"], row["author"], row["pointer"].get("asker")):
        if thread_direct.reserved_name(stream) or thread_direct.membership(conn, stream) is not None:
            return False
    if row["opening_words"] == "Private thread source" or (row["source_missing"] and not allow_missing):
        return False
    subject = _subject(row)
    source = conn.execute(f"""SELECT e.source_missing,({thread_home.VISIBLE_SUBJECT}) FROM v2_thread_entries e
        WHERE e.subject_kind=? AND e.subject_stream=? AND e.subject_id=? AND {thread_organization.VISIBLE_SOURCE}""",
                          (*subject, actor)).fetchone()
    if not source or (source[0] and not allow_missing):
        return False
    if source[1]:
        return True
    # Only status reads of this exact delegation can use a protected Home occurrence.
    from thread_home_route import handover_thread
    return status_thread is not None and handover_thread(conn, subject) == status_thread


def _goal(conn, ledger, row, destination, state):
    if row["detail"] != "filed" or row["subject_stream"] != "":
        return None
    event = registry.resolve(conn, row["subject_id"])
    if not _matches(row, event):
        return None
    source = event.pointer["thread_id"]
    if not _ordinary(conn, ledger, source) or registry.canonical_thread_id(conn, source) != destination:
        return None
    live = conn.execute(f"""SELECT target_kind,target_id,origin FROM v2_thread_tags
        WHERE {tags.SUBJECT_MATCH} AND retired_at IS NULL AND target_kind IN ('goal','lane')""",
                        _subject(row)).fetchall()
    goals = [(key, origin) for kind, key, origin in live if kind == "goal"]
    if len(goals) != 1 or goals[0][1] != "thread.file":
        return None
    epic = goals[0][0]
    if not EPIC_ID.fullmatch(epic) or state.get("available") is not True:
        return None
    record = state.get("goal_observations", {}).get(epic) or {}
    lane = (record.get("facts") or {}).get("lane_id")
    if (record.get("quality") != "fresh" or not lane
            or ("lane", lane, "thread.file") not in [tuple(item) for item in live]):
        return None
    visible = conn.execute("""SELECT work_state FROM v2_assistant_composite_lanes
        WHERE stream_id=? AND lane_id=?""", (ledger.composite_stream, lane)).fetchone()
    if not visible or visible[0] not in WORK_STATES:
        return None
    return {"kind": "goal_linked", "goal_id": goal_id(epic)}


def _associated(conn, ledger, subject, destination):
    owners = [key for kind, key in tags.live_tags(conn, subject) if kind == "thread"]
    return (len(owners) == 1 and _ordinary(conn, ledger, owners[0])
            and registry.canonical_thread_id(conn, owners[0]) == destination)


def _outcome(answer, envelope):
    if (answer.get("actor_class") != "direct_operator" or answer.get("actor_verified") is not True
            or answer.get("actor_stream_id") is not None or answer.get("source") is not None):
        return "answered"
    approval = envelope["options"][0]["value"]
    selections = answer.get("selections")
    text = answer.get("custom_text")
    if answer.get("text") is not None or answer.get("note") not in (None, ""):
        return "answered"
    if selections == [approval] and text is None and answer.get("choice", True) is True:
        value = answer.get("value")
        if (value is None or value == approval
                or value == {"schema_version": 1, "question_id": envelope["question_id"], "answer": approval}):
            return "approved"
    if (selections == [] and envelope.get("allow_custom") is True and isinstance(text, str)
            and text.strip() and text != QUESTION_SKIP_TEXT and answer.get("value") is None):
        return "feedback"
    return "answered"


def _review(conn, ledger, row, question, destination):
    kind, stream, identity = _subject(row)
    if stream != "" or not question or question["question_id"] != identity:
        return None
    origin = question.get("origin_thread_id")
    # Legacy asks can replace an envelope while retaining their creation
    # timestamp and ID. Bound asks are immutable in the specialist store.
    if not origin or not _ordinary(conn, ledger, origin):
        return None
    producer = question["producer_stream_id"]
    if (not producer or thread_direct.reserved_name(producer)
            or thread_direct.membership(conn, producer) is not None):
        return None
    assigned, _ = thread_work.owner(conn, origin, thread_assets.work_id(question))
    if not _ordinary(conn, ledger, assigned):
        return None
    effective = thread_assets._public(conn, ledger, origin, question)
    if effective != destination or not _ordinary(conn, ledger, effective):
        return None
    if (not _associated(conn, ledger, ("question", "", identity), destination)
            or not _associated(conn, ledger, (kind, stream, identity), destination)):
        return None
    envelope = json.loads(question["envelope"])
    if (envelope["question_id"] != identity or envelope["producer_stream_id"] != producer
            or not question.get("producer_session_generation")
            or envelope.get("producer_session_generation") != question["producer_session_generation"]
            or envelope.get("created_at") != question["created_at"]):
        return None
    # Ordinary questions can be untyped. A present card must still validate.
    if "card" not in envelope:
        return None
    card = validate_question_card(envelope["card"], response_mode=envelope["response_mode"],
                                  options=envelope["options"])
    if card["kind"] != "review" or "design" not in card:
        return None
    option = envelope["options"][0]
    if any(not isinstance(option.get(key), str) or not option[key].strip() for key in ("value", "label")):
        return None
    milestone = {"question_id": identity, "revision_id": card["design"]["revision_id"]}
    if kind == "question" and _matches(row, tags.question_entry(question)):
        return dict(milestone, kind="design_review")
    if kind == "answer" and _matches(row, tags.answer_entry(question)):
        answer = json.loads(question["answer"])
        if (envelope.get("answer") != answer or envelope.get("answered_at") != question["answered_at"]
                or answer.get("notification_id", question["notification_id"]) != question["notification_id"]
                or (answer.get("at") is not None and tags.instant(answer["at"]) != tags.instant(question["answered_at"]))):
            return None
        return dict(milestone, kind="design_result", outcome=_outcome(answer, envelope))
    return None


def _question_page(ledger, rows):
    identities = {row["subject_id"] for row in rows if row["subject_kind"] in tags.QUESTION_KINDS}
    if not identities:
        return {}
    try:
        with tags.open_questions(ledger.questions_path) as db:
            return {row["question_id"]: dict(row) for row in db.execute(
                f"SELECT * FROM {tags.QUESTION_TABLE} WHERE question_id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(identities)),))}
    except READ_ERRORS:
        return {}


def annotate(conn, ledger, rows, target, role, auth, *, full, include_milestones, extra_byte_budget=None):
    """Enrich in place after existing filtering and page sizing.

    The caller supplies the wire handler's original connection admission via
    auth, and any remaining serialized-frame allowance as extra_byte_budget.
    This helper never truncates, reorders or adds a row.
    """
    if (include_milestones is not True or full is not True or role != "operator"
            or target[0] != "thread" or not auth.get("credential_id")
            or not callable(auth.get("current_operator"))):
        return
    try:
        actor = thread_record.operator(ledger, auth)
        registry.require_enabled(conn)
        identity = target[1]
        destination = registry.canonical_thread_id(conn, identity)
        if (not _ordinary(conn, ledger, identity) or not _ordinary(conn, ledger, destination)
                or registry.canonical_thread_id(conn, destination) != destination):
            return
    except READ_ERRORS:
        return
    try:
        state = tags._state_conn(conn) if any(row["subject_kind"] == "thread_event" for row in rows) else {}
    except READ_ERRORS:
        state = {}
    questions = _question_page(ledger, rows)
    additions = []
    for row in rows:
        try:
            kind = row["subject_kind"]
            if kind not in {"thread_event", *tags.QUESTION_KINDS} or not _visible(conn, row, actor):
                continue
            if kind == "thread_event":
                milestone = _goal(conn, ledger, row, destination, state)
            else:
                milestone = _review(conn, ledger, row, questions.get(row["subject_id"]), destination)
            if milestone is None:
                continue
            cost = len(json.dumps({"milestone": milestone}, ensure_ascii=True).encode())
            if extra_byte_budget is not None:
                if cost > extra_byte_budget:
                    continue
                extra_byte_budget -= cost
            additions.append((row, milestone))
        except READ_ERRORS:
            continue
    # The socket and registry can change during optional source I/O.
    try:
        if thread_record.operator(ledger, auth) != actor:
            return
    except READ_ERRORS:
        return
    for row, milestone in additions:
        row["milestone"] = milestone
