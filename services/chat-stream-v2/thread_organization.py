"""Lane placement and review derived from existing thread events and live tags."""

import json

from _shared.lane_hues import resolve_hue
from store_routing import _member_finalized_conn
import thread_lifecycle as lifecycle
import thread_registry as registry
import thread_tags as tags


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


def file_thread(conn, stream, args, actor, generation):
    """The first lane on a filing event is home. Never reassign the work or copy messages."""
    registry.require_enabled(conn)
    registry.require_evolution(conn)
    identity = args.get("thread_id")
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
    if (home, linked, goal, generation is None) == (
            prior["home_lane"], prior["linked_lanes"], prior["goal"], prior["operator_override"]):
        return prior
    expected = args.get("expected_filing")
    if type(expected) is not int or expected != prior["sequence"]:
        raise ValueError("thread_filing_stale")
    event = conn.execute("""INSERT INTO v2_thread_events(thread_id,operation,actor,actor_generation,created_at)
        VALUES (?,'filed',?,?,?)""", (identity, actor, generation, tags.timestamp()))
    entry = registry.resolve(conn, event.lastrowid)
    tags.ensure_entry(conn, entry)
    targets = [("lane", lane) for lane in lanes]
    if goal is not None:
        targets.append(("goal", goal))
    tags.add_tags(conn, entry, targets, origin="thread.file", actor=actor, generation=generation)
    return filing(conn, identity)


def initialize(conn):
    # Link to the tag episode, so a later correction cannot revive old context.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_question_context (
        tag_id INTEGER PRIMARY KEY REFERENCES v2_thread_tags(id),
        input_id TEXT NOT NULL, prior_question_id TEXT, change_id TEXT, input_stream TEXT)""")
    if not any(row["name"] == "input_stream" for row in conn.execute(
            "PRAGMA table_info(v2_thread_question_context)")):
        conn.execute("ALTER TABLE v2_thread_question_context ADD COLUMN input_stream TEXT")


def link_context(conn, episode, context, stream, path, *, actor=None):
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
            if origin not in sources or audience(conn, origin) != owner or (actor is not None and actor != owner):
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
    if linked and path is not None:
        with tags.open_questions(path) as db:
            waiting = [key for key in linked if (row := tags.question_row(db, key)) and row["state"] == "open"]
    return {"source_ids": sources, "questions": questions, "waiting": waiting}


def waiting(conn, identity, path):
    return question_context(conn, identity, path)["waiting"]


def review(conn, ledger, actor):
    """Suggest candidates only. A final reply is evidence for review, never authority to close."""
    registry.require_enabled(conn)
    from thread_direct import audience, _show
    stream, questions_path = ledger.composite_stream, ledger.questions_path
    titles, settled, overdue = {}, [], []
    now = tags.timestamp()
    promises = {}
    for row in conn.execute("""SELECT owed_id,source_ids,due_at FROM v2_assistant_owed
            WHERE stream_id=? AND state='open' ORDER BY due_at,owed_id""", (stream,)):
        for source in json.loads(row["source_ids"]):
            promises.setdefault(source, []).append((row["owed_id"], row["due_at"]))
    for thread in conn.execute(registry.CURRENT + " ORDER BY t.thread_id", (stream,)):
        if thread["state"] != "open":
            continue
        identity = thread["thread_id"]
        owner = audience(conn, identity)
        if owner and owner != actor:
            continue
        private = _show(conn, ledger, identity, actor) if owner else None
        # Never group on the opaque shared label or across audiences.
        title = private["title"] if private else thread["title"]
        if not private or (private["turns"] and (private["turns"][0]["input"] or {}).get("confirmed")):
            titles.setdefault((owner, " ".join(title.casefold().split())), []).append(identity)
        sources = registry.thread_source_ids(conn, identity)
        inputs = [r[0] for r in conn.execute("""SELECT DISTINCT subject_id FROM v2_thread_tags
            WHERE target_kind='thread' AND target_id IN (SELECT value FROM json_each(?))
            AND subject_kind='operator_message' AND subject_stream=? AND retired_at IS NULL ORDER BY id""",
            (json.dumps(sources), stream))]
        outstanding = {item for source in inputs for item in promises.get(source, ())}
        due = sorted(item for item in outstanding if item[1] and item[1] <= now)
        overdue.extend(dict(thread_id=identity, owed_id=key, due_at=date) for key, date in due)
        if private and (private["pending"] or any(q["state"] == "open" for q in private["questions"])):
            continue
        if ((inputs or private) and not outstanding and all(_member_finalized_conn(conn, stream, key) for key in inputs)
                and not waiting(conn, identity, questions_path)):
            item = {"thread_id": identity, "answered": inputs}
            if private:
                item["direct_replies"] = [turn["reply"]["event_id"] for turn in private["turns"]]
            settled.append(item)
    return {"duplicates": [group for group in titles.values() if len(group) > 1],
            "settled": settled, "overdue": overdue,
            "due_returns": [item for item in lifecycle.due_returns(conn, stream, now)
                            if audience(conn, item["thread_id"]) in (None, actor)]}
