"""The desk's one current record per thread, the close check and the list of due threads."""

from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3

from retention import RetentionError
import thread_home
import thread_points as points
import thread_registry as registry
import thread_status_enforcement as enforcement
import thread_tags as tags

PLACE = "thread.place"
DUE = "thread.due"
PLACES = frozenset({"now", "next", "later", "parked"})
QUIET = timedelta(hours=3)
INVALID = "thread_place_invalid"
UNSETTLED = "thread_close_unsettled"
UNAUTHORIZED = "thread_ledger_unauthorized"
NOTHING_DUE = "No threads are due."
DUE_COMMAND = "agent-orch thread-ledger thread due"
NAMED = 5
STREAM = re.compile(r"[^\s:]+:[^\s]+")
# Seats the release checks spawn. Sends to them are not the operator's attention.
TEST_CHAT = re.compile(r"[^:]+:(?:v2-)?fleet-smoke-")


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_reviews (
        thread_id TEXT PRIMARY KEY, revision TEXT NOT NULL, filing_position TEXT NOT NULL,
        next_check TEXT, places_json TEXT NOT NULL, keep_open INTEGER NOT NULL DEFAULT 0, keep_open_until TEXT,
        actor TEXT NOT NULL, generation TEXT NOT NULL, saved_at TEXT NOT NULL)""")


def _record(conn, identity):
    return conn.execute("SELECT * FROM v2_thread_reviews WHERE thread_id=?", (identity,)).fetchone()


def _position(conn, identity):
    from thread_status import _history

    return points.filing_position(conn, identity, _history(conn, identity)[0])


def _kept_open(record, now=None):
    if record is None or not record["keep_open"]:
        return False
    until = record["keep_open_until"]
    return until is None or tags.instant(until) > (now or datetime.now(timezone.utc))


def _unplaced(record, seen):
    """None when every statement was there to see at the desk's last call and each spec and goal has a place."""
    filed = [point for point in seen if point["home"]]
    if not filed:
        return None
    last = int(record["filing_position"].partition(".")[2]) if record else 0
    places = {(item["kind"], item["id"]) for item in json.loads(record["places_json"])} if record else set()
    named = {(point["home"]["kind"], point["home"]["id"]) for point in filed
             if "replaced_by" not in point and point["home"]["kind"] in ("spec", "goal")}
    missing = sorted(f"{kind}:{identity}" for kind, identity in named - places)
    return missing if missing or max(point["statement"] for point in filed) > last else None


def missing_basics(conn, identity, history, record, seen):
    """Thread placement is independent of the list of individual points to review."""
    from store_work_lanes import open_accountable_lane_conn
    from thread_leads import current_lead
    from thread_organization import filing

    if not current_lead(conn, identity):
        return []
    missing = [] if any(fact["kind"] == "objective" for fact in history) else ["objective"]
    if not (filing(conn, identity)["home_lane"] or open_accountable_lane_conn(conn, identity)
            or any("replaced_by" not in point and (point["home"] or {}).get("kind") in {"spec", "lane"}
                   for point in seen)
            or record and any(place["kind"] == "spec" for place in json.loads(record["places_json"]))):
        missing.append("home")
    return missing


def reader_missing(conn, ledger, identity, actor, history):
    seen = points.visible(conn, ledger, identity, actor, history, strict=True)
    return missing_basics(conn, identity, history, _record(conn, identity), seen)


def without_place(conn, ledger, actor):
    """One plain line for each of the first threads whose lead works without a lane or an objective."""
    from thread_organization import filing
    from thread_review_events import visible
    from thread_status import SOURCE_ERRORS, _history

    lines, more = {}, 0
    if not enforcement.enabled(conn):
        return lines, []
    for row in conn.execute(registry.CURRENT + " ORDER BY t.rowid", (ledger.composite_stream,)).fetchall():
        identity = row["thread_id"]
        try:
            if not visible(conn, ledger, identity, placement=True):
                continue
            history = _history(conn, identity)[0]
            # Reading the points is only needed when the plain records leave something open.
            missing = (missing_basics(conn, identity, history, _record(conn, identity), [])
                       and reader_missing(conn, ledger, identity, actor, history))
            sequence = filing(conn, identity)["sequence"]
        except SOURCE_ERRORS:
            continue
        if missing and len(lines) == NAMED:
            more += 1
        elif missing:
            lines[identity] = f"{row['title']} ({identity}): " + ", ".join(
                words for name, words in (("home", "no lane"), ("objective", "no objective")) if name in missing) + "."
            if "home" in missing:
                lines[identity] += (f" Set the lane with: agent-orch thread-ledger thread file {identity} "
                                    f"--expected-filing {sequence} --home-lane LANE_ID")
    return lines, [*lines.values(), *([f"{more} more without a lane or an objective."] if more else [])]


def answered(conn, identity):
    from thread_leads import current_lead
    from thread_status_reminders import CURSOR

    lead = current_lead(conn, identity)
    return lead and conn.execute("""SELECT 1 FROM v2_thread_filing_state
        WHERE source=? AND subject_stream=? AND subject_id=? AND position>0""",
        (CURSOR, lead["stream_id"], lead["generation"])).fetchone() is not None


def placement(conn, identity, seen, history, record):
    missing = missing_basics(conn, identity, history, record, seen)
    unplaced = _unplaced(record, seen)
    return missing + (unplaced or []) if missing else unplaced


def status(conn, ledger, identity, role, seen, history):
    """`seen` holds the points this reader may see, so no other home is named."""
    record = _record(conn, identity)
    unplaced = placement(conn, identity, seen, history, record)
    result = {"placed": unplaced is None, "unplaced": unplaced or []}
    if role == "desk":
        result["revision"] = registry.revision(conn, identity, ledger.questions_path)
        fits = record and record["revision"] == registry.state(conn, identity, ledger.questions_path)
        result["review"] = record and {
            "revision": result["revision"] if fits else record["revision"], "filing_position": record["filing_position"],
            "next_check": record["next_check"], "places": json.loads(record["places_json"]),
            "keep_open": bool(record["keep_open"]), "keep_open_until": record["keep_open_until"],
            "saved_at": record["saved_at"]}
    return result


def _time(value):
    if not isinstance(value, str):
        raise ValueError(INVALID)
    try:
        return tags.timestamp(tags.instant(value))
    except (ValueError, OverflowError) as exc:
        raise ValueError(INVALID) from exc


def _places(value):
    if not isinstance(value, list):
        raise ValueError(INVALID)
    seen = set()
    for item in value:
        if (not isinstance(item, dict) or not {"kind", "id", "place"} <= set(item) <= {"kind", "id", "place", "lead"}
                or item["kind"] not in ("spec", "goal") or item["place"] not in PLACES
                or (item["place"] == "now") != ("lead" in item)
                or "lead" in item and not (isinstance(item["lead"], str) and STREAM.fullmatch(item["lead"]))):
            raise ValueError(INVALID)
        points.validate_home({"kind": item["kind"], "id": item["id"]})
        if (item["kind"], item["id"]) in seen:
            raise ValueError(INVALID)
        seen.add((item["kind"], item["id"]))
    return value


def place(conn, ledger, args, role, actor, generation, *, check_only=False):
    """Only the bound desk at its current generation reaches the desk role."""
    import thread_discussion
    from thread_status import TRANSPORT_FIELDS, _authorize_read_scope, _history

    if role != "desk":
        raise ValueError(UNAUTHORIZED)
    fields = set(args) - TRANSPORT_FIELDS
    required = {"thread_id", "expected_revision", "filing_position", "places"}
    if not required <= fields <= required | {"next_check", "keep_open", "keep_open_until"}:
        raise ValueError(INVALID)
    identity = args["thread_id"]
    registry.require_enabled(conn)
    _authorize_read_scope(conn, identity)
    current = registry._show(conn, ledger.composite_stream, identity, questions_path=ledger.questions_path)
    if current["state"] not in ("open", "parked") or current["canonical_thread_id"] != identity:
        raise ValueError("thread_not_open")
    places = _places(args["places"])
    next_check = _time(args["next_check"]) if "next_check" in args else None
    # An unclean read cannot bless a statement corrected since.
    if args["expected_revision"] != current["revision"] or args["filing_position"] != _position(conn, identity):
        raise ValueError("thread_revision_conflict")
    if check_only:
        return
    prior = _record(conn, identity)
    keep_open, until = (prior["keep_open"], prior["keep_open_until"]) if prior else (0, None)
    if "keep_open" in args or "keep_open_until" in args:
        keep_open = args.get("keep_open", True)
        until = _time(args["keep_open_until"]) if "keep_open_until" in args else None
        if type(keep_open) is not bool or until and not keep_open:
            raise ValueError(INVALID)
        if keep_open and until is None:
            now = datetime.now(timezone.utc)
            # Preserve an operator hold and never extend a timed hold by repeating the request.
            if _kept_open(prior, now):
                until = prior["keep_open_until"]
            else:
                check = tags.instant(next_check) if next_check else None
                end = now + thread_discussion.INTERVAL
                until = tags.timestamp(check if check and now < check < end else end)
    conn.execute("INSERT OR REPLACE INTO v2_thread_reviews VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (identity, registry.state(conn, identity, ledger.questions_path), args["filing_position"], next_check,
                  json.dumps(places, sort_keys=True), int(keep_open), until, actor, generation, tags.timestamp()))
    # Only the desk's own word sets a hold. One that is carried along, or has ended, says nothing new.
    hold = keep_open and ("keep_open" in args or "keep_open_until" in args)
    withdrawn = hold and registry.lifecycle.withdraw(conn, identity)
    if hold:
        thread_discussion.remember_hold(conn, ledger, identity)
        registry.lifecycle.later_word(conn, identity, ledger.questions_path)
    elif prior and prior["keep_open"] and not keep_open:
        thread_discussion.released(conn, identity)
    history = _history(conn, identity)[0]
    seen = points.visible(conn, ledger, identity, actor, history, strict=True)
    result = {"thread_id": identity, **status(conn, ledger, identity, role, seen, history)}
    result["text"] = f"{identity} " + ("placed" if result["placed"] else "not placed: " + ", ".join(result["unplaced"]))
    if withdrawn:
        result["finish_withdrawn"] = True
        result["text"] += "\nThe finish that was waiting is withdrawn. The thread stays open."
        if withdrawn is not True:
            result["text"] += f" It was the operator's {withdrawn}."
    return result


def _checked(conn, identity):
    value = tags.setting(conn, tags.CLOSE_CHECK)
    return value == "on" or identity in value.split(",")


def guard_close(conn, ledger, identity, actor, *, consent=False, filings=None):
    """Refuse a finish or merge while the thread's points are unsettled. Runs inside that transaction."""
    from thread_review_events import enabled, guard_home, job

    row = job(conn, identity)
    if row and row["show_first"] and not consent:
        raise ValueError("thread_show_first")
    if row and (row["question_needed"] or row["feedback"]):
        raise ValueError("thread_question_required" if row["question_needed"] else "thread_feedback_pending")
    if enabled(conn):
        from thread_direct import audience
        from thread_lifecycle import check_close, check_pending
        from thread_organization import waiting

        sources = registry.thread_source_ids(conn, identity)
        guard_home(conn, ledger, sources)
        if not _checked(conn, identity) or not enforcement.enabled(conn) or not enforcement.activation(conn):
            raise ValueError(enforcement.UNAVAILABLE)
        if audience(conn, identity) is None:
            # Legacy unmanaged finish can otherwise release a delegated reply.
            for source in sources:
                check_pending(conn, ledger.composite_stream, source, preserve_owed=True)
            check_close(conn, identity, ledger.questions_path, None)
            if waiting(conn, identity, ledger.questions_path):
                raise ValueError("thread_question_pending")
    try:
        retained = None
        if filings:
            import thread_duties
            # A second merge must leave earlier filings readable as well.
            for source in registry.thread_source_ids(conn, identity):
                item = filings.get(source)
                if item:
                    pending = thread_duties.filing_work(conn, ledger, source, item)
                    if source == identity:
                        retained = pending
        if not _checked(conn, identity) or not enforcement.enabled(conn):
            return
        missing = _missing(conn, ledger, identity, actor, retained)
    except (RetentionError, sqlite3.Error, OSError, KeyError, TypeError) as exc:
        raise ValueError(enforcement.UNAVAILABLE) from exc
    if missing:
        raise ValueError(f"{UNSETTLED}: {identity} " + "; ".join(missing))


def _missing(conn, ledger, identity, actor, retained=None):
    """What is unsettled. A record that cannot be read would look settled, so each lookup is strict."""
    from thread_status import SOURCE_FIELDS, _history, _rows
    from thread_review_events import enabled

    rolling = enabled(conn)
    states = ("open", "parked", "finished") if rolling or retained else ("open", "parked")
    try:
        if not enforcement.scoped(conn, ledger, identity, states):
            if rolling:
                from thread_direct import audience
                if audience(conn, identity) is None:
                    raise ValueError(enforcement.UNAVAILABLE)
            return []
    except ValueError as exc:
        if rolling or str(exc).endswith("unavailable"):
            raise
        return []  # Protected and private threads are not counted.
    tags.archived_event_table(conn)
    enforcement.require_records(conn, identity, actor, _rows(
        conn, identity, actor, kinds=enforcement.INPUT_KINDS, own=True))
    records, _ = _history(conn, identity)
    seen = points.visible(conn, ledger, identity, actor, records, strict=True)
    missing = []
    unfiled = points.open_points(seen)
    if retained:
        unfiled = [p for p in unfiled if p["point"] not in retained.points]
    if unfiled:
        missing.append("not filed " + ", ".join(point["id"] for point in unfiled))
    pending = enforcement.pending(conn, ledger, identity, actor, records, states=states, strict=True,
                                  limit=None if retained else 10)
    if retained:
        pending = [m for m in pending if tuple(m["source"][f] for f in SOURCE_FIELDS) not in retained.messages]
    if pending:
        missing.append("messages not saved " + ", ".join(item["source"]["subject_id"] for item in pending))
    # The desk can place or hold a thread only while it is open or parked.
    current = conn.execute(registry.CURRENT + " AND t.thread_id=?", (ledger.composite_stream, identity)).fetchone()
    if current["state"] in ("open", "parked"):
        record = _record(conn, identity)
        if (unplaced := _unplaced(record, seen)) is not None:
            missing.append("not placed by the desk" + (" " + ", ".join(unplaced) if unplaced else ""))
        if _kept_open(record):
            missing.append("kept open" + (" until " + record["keep_open_until"] if record["keep_open_until"] else ""))
    return missing


def quiet_since(last, elsewhere, now):
    """When the operator had left a thread for the quiet time while writing elsewhere, or None."""
    later = [at for at in elsewhere if at > last]
    if not later:
        return None
    since = max(last + QUIET, min(later))
    return since if since <= now else None


def _coverage(conn):
    """Whether every admitted operator input has been filed. Without that, silence is not proven."""
    from thread_status import _frontier

    if (current := _frontier(conn)) is None:
        return False
    positions = dict(conn.execute("""SELECT source,position FROM v2_thread_filing_state
        WHERE subject_stream='' AND subject_id=''"""))
    return all(positions.get(source, 0) >= position for source, position in current.items())


def _proven(conn, ledger, rows, *, skip_unread=False):
    """When the operator is proven to have written the first of these. Relays and test chats do not count."""
    from thread_ledger import _entry_out
    from thread_status import _resolve_visible_row

    unread = None
    for raw in rows:
        row = raw if isinstance(raw, dict) else _entry_out(raw)
        if row["author"] != "operator" or TEST_CHAT.match(row["subject_stream"]):
            continue
        try:
            if _resolve_visible_row(conn, ledger, row, strict=True):
                return tags.instant(row["happened_at"])
        except ValueError as exc:
            if not skip_unread:
                raise
            unread = exc
    if unread is not None:
        raise unread


def _elsewhere(conn, ledger, last):
    """The operator's first message after `last`. The thread has none later, so it was sent elsewhere."""
    kinds = ",".join("?" for _ in enforcement.INPUT_KINDS)
    # Any later message proves it, so one that cannot be read matters only when there is no other.
    found = _proven(conn, ledger, conn.execute(f"""SELECT * FROM v2_thread_entries
        WHERE happened_at>? AND entry_kind IN ({kinds}) ORDER BY happened_at""",
        (tags.timestamp(last), *enforcement.INPUT_KINDS)), skip_unread=True)
    return [found] if found else []


def _left(conn, ledger, identity, actor, record, started, now):
    """The operator's last message, whether that is known, and why the thread is due by silence."""
    from thread_status import _rows

    rows = _rows(conn, identity, actor, kinds=enforcement.INPUT_KINDS)
    enforcement.require_records(conn, identity, actor, rows)
    written = _proven(conn, ledger, rows)
    opened = tags.instant(conn.execute("""SELECT created_at FROM v2_thread_events WHERE thread_id=? AND operation='opened'
        ORDER BY sequence LIMIT 1""", (identity,)).fetchone()[0])
    if not written and not (started and tags.instant(started[0]) <= opened):
        return None, False, None
    last, reason = written or opened, None
    task = conn.execute("SELECT task_due_at,task_id,judgment FROM v2_thread_review_jobs WHERE thread_id=?",
                        (identity,)).fetchone()
    # The ordinary desk task owns silence. Keep explicitly dated checks and coverage exceptions separate.
    if task and any(task):
        return written and tags.timestamp(written), True, None
    if quiet_since(last, _elsewhere(conn, ledger, last), now):
        if record is None:
            reason = "first_review"
        elif (record["revision"], record["filing_position"]) != (
                registry.state(conn, identity, ledger.questions_path), _position(conn, identity)):
            reason = "changed"
    return written and tags.timestamp(written), True, reason


def due(conn, ledger, args, role, actor, now=None):
    """Computed from the desk's record, the operator's message times and the coverage rows."""
    from thread_status import TRANSPORT_FIELDS

    if role != "desk":
        raise ValueError(UNAUTHORIZED)
    import thread_review_events
    registry.require_enabled(conn)
    if set(args) - TRANSPORT_FIELDS == {"preview"} and args["preview"] is True:
        return thread_review_events.preview(conn, ledger)
    if set(args) - TRANSPORT_FIELDS:
        raise ValueError(INVALID)
    import thread_staffing

    # A thread that waits for the desk is due whether or not reviews are on, and it comes first.
    tasks = thread_staffing.due(conn, ledger, actor)
    result = _due(conn, ledger, actor, now or datetime.now(timezone.utc))
    named, lines = without_place(conn, ledger, actor)
    lines = [item["text"] for item in tasks] + lines
    if lines:
        bare = tuple(f"{identity} unplaced " for identity in named)
        rest = [line for line in result["text"].split("\n") if line != NOTHING_DUE and not line.startswith(bare)]
        result["text"] = "\n".join([*lines, *rest])
    return {"tasks": tasks, **result}


def _due(conn, ledger, actor, now):
    from thread_direct import audience
    from thread_status import _history
    import thread_review_events

    if thread_review_events.enabled(conn):
        return thread_review_events.due(conn, ledger, actor, now)
    covered = _coverage(conn)
    started = conn.execute("""SELECT happened_at FROM v2_thread_filing_state
        WHERE source='started' AND subject_stream='' AND subject_id=''""").fetchone()
    threads, unknown, missed = [], [], []
    for row in conn.execute(registry.CURRENT + " AND " + thread_home.VISIBLE_THREAD + " ORDER BY t.rowid",
                            (ledger.composite_stream,)).fetchall():
        identity = row["thread_id"]
        if row["state"] != "open" or audience(conn, identity) is not None:
            continue
        try:
            thread_home.require_ordinary(conn, identity)
        except ValueError:
            continue
        flagged = {tuple(item) for item in conn.execute(f"""SELECT subject_kind,subject_stream,subject_id
            FROM {enforcement.TABLE} WHERE thread_id=? AND missed_at IS NOT NULL""", (identity,))}
        record = _record(conn, identity)
        kept = _kept_open(record, now)
        item = {"thread_id": identity, "title": row["title"], "reason": None, "operator_last_at": None,
                "next_check": record and record["next_check"]}
        known = kept or covered
        try:
            if flagged:
                missed.extend({"thread_id": identity, "title": row["title"], **found} for found in enforcement.pending(
                    conn, ledger, identity, actor, _history(conn, identity)[0], subjects=flagged, limit=None, strict=True))
            if known and not kept:
                item["operator_last_at"], known, item["reason"] = _left(
                    conn, ledger, identity, actor, record, started, now)
            if (not item["reason"] and enforcement.enabled(conn) and answered(conn, identity)
                    and reader_missing(conn, ledger, identity, actor, _history(conn, identity)[0])):
                item["reason"] = "unplaced"
        except enforcement.SOURCE_ERRORS:
            known = False
        if not kept and record and record["next_check"] and tags.instant(record["next_check"]) <= now:
            item["reason"] = "next_check"
        if item["reason"]:
            threads.append(item)
        elif not known:
            unknown.append(item)
    lines = [f"{item['thread_id']} {item['reason']} {item['title']}" for item in threads]
    lines += [f"{item['thread_id']} missed {item['missing_action']} {item['source']['subject_id']}" for item in missed]
    lines += [f"{item['thread_id']} unknown {item['title']}" for item in unknown]
    return {"threads": threads, "missed": missed, "unknown": unknown, "text": "\n".join(lines) or NOTHING_DUE}
