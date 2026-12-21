"""The current work tag is distinct from the thread that recorded the original."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from _shared.assets_store import report_work_id, thread_report_work
from _shared.notifications_store import thread_card_consumed
import thread_tags as tags

PREVIEW = "thread.merge.undo.preview"
UNDO = "thread.merge.undo"
INVALID = "thread_work_tags_invalid"


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_work_tags (
        work_id TEXT PRIMARY KEY, origin TEXT NOT NULL REFERENCES v2_threads(thread_id),
        thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        sequence INTEGER REFERENCES v2_thread_events(sequence))""")
    for name in ("thread_id", "origin"):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_thread_work_{name} ON v2_thread_work_tags({name},work_id)")


def owner(conn, origin, key):
    row = conn.execute("SELECT origin,thread_id,sequence FROM v2_thread_work_tags WHERE work_id=?", (key,)).fetchone()
    if not row:
        return origin, 0
    if row[0] != origin:
        raise ValueError("thread_work_origin_mismatch")
    return row[1], row[2] or 0


def assignments(conn, sources, kind):
    """Only tags entering or leaving this group affect an origin-based query."""
    result = {}
    for identity in sources:
        for row in conn.execute("""SELECT origin,work_id,thread_id FROM v2_thread_work_tags
                WHERE (origin=? OR thread_id=?) AND thread_id!=origin AND work_id GLOB ?""",
                                (identity, identity, kind + ":*")):
            result[row[0], row[1]] = row[2]
    return result


def question_work(conn, db, sources):
    columns = {r["name"] for r in db.execute("PRAGMA table_info(agent_questions)")}
    if not columns:
        raise ValueError("thread_ledger_source_unavailable")
    if "origin_thread_id" not in columns:
        return
    mapping = assignments(conn, sources, "question")
    for origin in set(sources) | {key[0] for key in mapping}:
        for row in db.execute("""SELECT question_id,envelope,state FROM agent_questions
                WHERE origin_thread_id=? AND state IN ('open','answered')""", (origin,)):
            key = "question:" + row[0]
            if mapping.get((origin, key), origin) in sources:
                yield key, origin, row


def _external(stack, path, writing):
    if not path:
        return None
    # A zero-wait reservation keeps the inspected open set fixed through the
    # ledger commit. No external database is written or created here.
    url = Path(path).absolute().as_uri() + ("?mode=rw" if writing else "?mode=ro")
    db = stack.enter_context(closing(sqlite3.connect(url, uri=True, timeout=0)))
    db.row_factory = sqlite3.Row
    db.execute("BEGIN IMMEDIATE" if writing else "BEGIN")
    return db


def plan(conn, ledger, args, stack, *, writing=False):
    import thread_registry as registry
    import thread_record
    import thread_direct

    source, target = args.get("thread_id"), args.get("survivor_id")
    if not isinstance(source, str) or not isinstance(target, str) or source == target:
        raise ValueError("thread_merge_invalid")
    stream = ledger.composite_stream
    if registry.canonical_thread_id(conn, source) != target:
        raise ValueError("thread_merge_invalid")
    sources = registry.thread_source_ids(conn, target)

    def public(identity):
        return (thread_direct.audience(conn, identity) is None and conn.execute(
                "SELECT 1 FROM v2_threads WHERE stream_id=? AND thread_id=?", (stream, identity)).fetchone())

    for identity in sources:
        if not public(identity):
            raise ValueError("thread_merge_access_conflict")
    pending = {}
    linked = []
    for row in thread_record.pending_rows(conn, sources, 0, -1):
        pending["request:" + row["input_request_id"]] = row["stream_id"].removeprefix("thread:")
    if pending:
        thread_record.guard_merge(conn, ledger, source, target)
    try:
        notify = getattr(ledger.server, "notify", None)
        assets = getattr(notify, "report_assets", None)
        # A legacy questions-only ledger has no report store. Once thread
        # assets have been configured, even setting writes off retains the
        # setting row. Require both stores on that path across rollback.
        configured = conn.execute("SELECT 1 FROM kv WHERE k=?", (tags.ASSET_WRITES,)).fetchone()
        if configured and (not ledger.questions_path or not getattr(assets, "_db_path", None)):
            raise ValueError("thread_ledger_source_unavailable")
        questions = _external(stack, ledger.questions_path, writing)
        reports = _external(stack, assets._db_path, writing) if assets else None
        if questions:
            for key, origin, row in question_work(conn, questions, sources):
                pending[key] = origin
                card = (json.loads(row["envelope"]) or {}).get("card") or {}
                if card.get("kind") == "review" and card.get("subkind") == "report":
                    publication = card["report"]
                    linked.append((key, report_work_id(publication["stream_id"], publication["asset_id"],
                                                       publication["revision"])))
        if reports:
            for item, needs_card in thread_report_work(reports, sources, assignments(conn, sources, "report")):
                if needs_card and questions and thread_card_consumed(questions, item):
                    continue
                pending[report_work_id(*item[1:])] = item[0]
    except sqlite3.Error as exc:
        busy = getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        raise ValueError("thread_review_busy" if busy else "thread_ledger_source_unavailable") from exc
    for origin in set(pending.values()) - set(sources):
        if not public(origin):
            raise ValueError("thread_merge_access_conflict")
    items = []
    for key, origin in sorted(pending.items()):
        current, _ = owner(conn, origin, key)
        items.append(dict(work_id=key, origin_thread_id=origin, thread_id=source if current == source else target))
    return items, linked


def validate(conn, ledger, args, stack):
    import thread_registry as registry
    from thread_lifecycle import details, _latest_state
    source, target = args["thread_id"], args.get("survivor_id")
    items, linked = plan(conn, ledger, args, stack, writing=True)
    choices = args.get("work_tags", [] if not items else None)
    if not isinstance(choices, list) or len(choices) != len(items):
        raise ValueError(INVALID)
    defaults = {item["work_id"]: item for item in items}
    by_id = {}
    for choice in choices:
        if not isinstance(choice, dict) or not isinstance(choice.get("work_id"), str):
            raise ValueError(INVALID)
        key = choice["work_id"]
        dest = choice.get("thread_id")
        if (key in by_id or key not in defaults or dest not in (source, target)
                or choice != dict(defaults[key], thread_id=dest)):
            raise ValueError(INVALID)
        by_id[key] = dest
    if any(report in by_id and by_id[question] != by_id[report] for question, report in linked):
        raise ValueError(INVALID)
    if source in by_id.values() and details(conn, _latest_state(conn, source)["sequence"])["source_state"] == "finished":
        raise ValueError("thread_transition_invalid")
    if target in by_id.values() and conn.execute(registry.CURRENT + " AND t.thread_id=?",
            (ledger.composite_stream, target)).fetchone()["state"] == "finished":
        raise ValueError("thread_transition_invalid")
    return choices


def apply(conn, source, sequence, choices):
    for item in choices:
        origin, key, destination = item["origin_thread_id"], item["work_id"], item["thread_id"]
        current, previous = owner(conn, origin, key)
        # A sibling still merged into the destination keeps its own membership.
        if current != source and destination != source:
            destination = current
        if destination == current and previous:
            continue
        conn.execute("""INSERT INTO v2_thread_work_tags(work_id,origin,thread_id,sequence) VALUES(?,?,?,?)
            ON CONFLICT(work_id) DO UPDATE SET thread_id=excluded.thread_id,sequence=excluded.sequence""",
            (key, origin, destination, sequence if destination != current else None))
