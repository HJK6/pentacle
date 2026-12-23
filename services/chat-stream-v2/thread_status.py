"""Authored thread facts and their source-checked history."""

from contextlib import nullcontext
import hashlib
import json
import re
import sqlite3

from _shared.advisor_rule import OPERATOR_ORIGIN
from retention import RetentionError
import thread_direct
import thread_home
import thread_leads
import thread_organization as organization
import thread_peer_ingress as peer
import thread_record
import thread_registry as registry
import thread_tags as tags
import thread_status_enforcement as enforcement

READ = "thread.status"
UPDATE = "thread.update"
ACTIONS = frozenset({READ, UPDATE})
MAX_BATCH_BYTES = 16 * 1024
MAX_TEXT = 500
PAGE_SIZE = 25
PREVIEW_ROW_LIMIT = 64
PREVIEW_BATCH_LIMIT = 12
PREVIEW_CHARS = 160
SOURCE_FIELDS = ("subject_kind", "subject_stream", "subject_id")
TRANSPORT_FIELDS = {"type", "request_id", "msg_id", "client", "from_stream_id", "stream_token",
                    "_auth_context", "_client_websocket"}
UNAUTHORIZED = "thread_ledger_unauthorized"
INVALID = "thread_status_invalid"
SOURCE_ERRORS = (RetentionError, sqlite3.Error, OSError, ValueError, KeyError, TypeError, OverflowError)


def initialize(conn):
    # An atomic batch preserves its original receipt even if it changed no facts.
    # Its changed records have contiguous per-thread sequences; empty batches have
    # no sequence, timestamp or freshness in the user-visible history.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_status_batches (
        thread_id TEXT NOT NULL, retry_key TEXT NOT NULL, writer TEXT NOT NULL,
        generation TEXT NOT NULL, digest TEXT NOT NULL,
        first_sequence INTEGER, last_sequence INTEGER, saved_at TEXT NOT NULL,
        frontier_json TEXT NOT NULL, changes_json TEXT NOT NULL,
        PRIMARY KEY(thread_id, retry_key), UNIQUE(thread_id, last_sequence)
    )""")


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _text(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT
            or tags.REASON_CONTROL.search(value)):
        raise ValueError(INVALID)
    return value


def _source_identity(source):
    if (not isinstance(source, dict) or set(source) != set(SOURCE_FIELDS)
            or not all(isinstance(source[field], str) and len(source[field]) <= 500
                       and not tags.REASON_CONTROL.search(source[field]) for field in SOURCE_FIELDS)
            or source["subject_kind"] not in tags.SUBJECT_KINDS or not source["subject_id"]):
        raise ValueError(INVALID)
    return tuple(source[field] for field in SOURCE_FIELDS)


def _validate(changes):
    try:
        encoded = _json(changes).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError(INVALID) from exc
    if not isinstance(changes, list) or not changes or len(encoded) > MAX_BATCH_BYTES:
        raise ValueError(INVALID)
    singleton = set()
    decision_sources = set()
    mark_sources = {}
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError(INVALID)
        kind = change.get("kind")
        fields = set(change) - {"kind", "source"}
        if kind == "objective" and fields == {"text"}:
            key = ("objective",)
            texts = fields
        elif kind == "check" and fields == {"check_id", "text", "state"}:
            if (not isinstance(change["check_id"], str) or not tags.GENERIC_ID.fullmatch(change["check_id"])
                    or change["state"] not in ("open", "met")):
                raise ValueError(INVALID)
            key = ("check", change["check_id"])
            texts = {"text"}
        elif kind == "decision" and {"choice"} <= fields <= {"choice", "reason", "supersedes"}:
            if "supersedes" in fields and (type(change["supersedes"]) is not int
                                           or not 0 < change["supersedes"] < 2**63):
                raise ValueError(INVALID)
            key = None
            texts = fields - {"supersedes"}
        elif kind == "mark" and fields == {"classification"}:
            if not isinstance(change["classification"], str) or change["classification"] not in enforcement.LABELS:
                raise ValueError(INVALID)
            key = None
            texts = ()
        elif kind == "progress" and fields in ({"result", "next", "owner"}, {"outcome"}):
            key = ("progress",)
            texts = fields
        else:
            raise ValueError(INVALID)
        for field in texts:
            _text(change[field])
        if key is not None:
            if key in singleton:
                raise ValueError(INVALID)
            singleton.add(key)
        source = change.get("source")
        if kind != "progress" or source is not None:
            identity = _source_identity(source)
            if kind == "decision":
                if identity in decision_sources:
                    raise ValueError(INVALID)
                decision_sources.add(identity)
            if kind == "mark":
                label = change["classification"]
                if identity in mark_sources and mark_sources[identity] != label:
                    raise ValueError(INVALID)
                mark_sources[identity] = label
    return hashlib.sha256(encoded).hexdigest()


def _require_current_lead(conn, identity, actor, generation):
    # Check custody before exposing any target-specific errors. A different
    # seat receives the same refusal for an absent, open or closed thread.
    if (not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity)
            or not thread_leads.seat_active(conn, actor, generation)):
        raise ValueError(UNAUTHORIZED)
    try:
        if (thread_leads.current_lead(conn, identity) != {"stream_id": actor, "generation": generation}
                or not thread_leads.lead_may_read(conn, actor, generation, identity)):
            raise ValueError(UNAUTHORIZED)
    except ValueError as exc:
        raise ValueError(UNAUTHORIZED) from exc


def authorize_read(conn, ledger, identity, role, actor, generation, auth):
    registry.require_enabled(conn)
    if role == "operator":
        thread_record.operator(ledger, auth)
    elif role == "seat":
        _require_current_lead(conn, identity, actor, generation)
    elif role != "desk":
        raise ValueError(UNAUTHORIZED)
    _authorize_read_scope(conn, identity)
    registry._show(conn, ledger.composite_stream, identity)


def _authorize_read_scope(conn, identity):
    if not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity):
        raise ValueError("thread_id_invalid")
    thread_home.require_ordinary(conn, identity)
    if thread_direct.audience(conn, identity) is not None:
        raise ValueError(UNAUTHORIZED)


def authorize_write(conn, ledger, identity, role, actor, generation):
    registry.require_enabled(conn)
    if role != "seat":
        raise ValueError(UNAUTHORIZED)
    _require_current_lead(conn, identity, actor, generation)
    if organization.require_home_filing_scope(conn, ledger, identity, actor, generation, role=role) != [identity]:
        raise ValueError(UNAUTHORIZED)


def _rows(conn, identity, actor, *, subjects=None, kinds=None):
    from thread_ledger import timeline_rows

    if subjects is not None and not subjects:
        return []
    return timeline_rows(conn, ("thread", identity), actor=actor, subjects=subjects, work=True,
                         kinds=kinds, limit=len(subjects) if subjects is not None else 2**63 - 1)


def resolve_source(conn, ledger, identity, actor, subject):
    rows = _rows(conn, identity, actor, subjects=[subject])
    return _resolve_row(conn, ledger, actor, rows[0]) if rows else None


def _resolve_sources(conn, ledger, identity, actor, subjects):
    return {tuple(row[field] for field in SOURCE_FIELDS): _resolve_row(conn, ledger, actor, row)
            for row in _rows(conn, identity, actor, subjects=list(subjects))}


def _resolve_row(conn, ledger, actor, row):
    from thread_milestones import _visible

    if not _visible(conn, row, actor):
        return None
    subject = tuple(row[field] for field in SOURCE_FIELDS)
    kind, stream, key = subject
    try:
        if kind == "operator_message":
            route = _operator_route(conn, row)
            if (not route or route["operator_origin"] != OPERATOR_ORIGIN
                    or not str(route["actor_stream_id"] or "").removeprefix("operator:")):
                return None
        questions = tags.open_questions(ledger.questions_path) if kind in tags.QUESTION_KINDS else nullcontext(None)
        with questions as question_db:
            if kind == "direct_message" and row["pointer"].get("receipt_source"):
                entry = peer.resolve_operator_tell(conn, key, stream, receipt_source=row["pointer"]["receipt_source"])
            else:
                entry = tags.resolve(conn, kind, key, stream, question_db=question_db, memory_root=ledger.memory_root)
        if (entry is None or entry.missing or entry.subject != subject or entry.kind != row["entry_kind"]
                or entry.author != row["author"]
                or tags.timestamp(tags.instant(entry.happened_at)) != row["happened_at"]
                or any(row["pointer"].get(field) != value for field, value in entry.pointer.items())):
            return None
        return dict(zip(SOURCE_FIELDS, subject), happened_at=row["happened_at"])
    except SOURCE_ERRORS:
        return None


def _history(conn, identity):
    records = []
    frontiers = {}
    for batch in conn.execute("""SELECT changes_json,frontier_json FROM v2_thread_status_batches
            WHERE thread_id=? AND last_sequence IS NOT NULL ORDER BY last_sequence""", (identity,)):
        changes = json.loads(batch["changes_json"])
        records.extend(changes)
        frontier = json.loads(batch["frontier_json"])
        frontiers.update((record["sequence"], frontier) for record in changes)
    return records, frontiers


def _fold(records):
    objective = progress = None
    checks = {}
    decisions = {}
    superseded = set()
    for record in records:
        kind = record["kind"]
        if kind == "objective":
            objective = record
        elif kind == "check":
            checks[record["check_id"]] = record
        elif kind == "progress":
            progress = record
        else:
            decisions[record["sequence"]] = record
            if "supersedes" in record:
                superseded.add(record["supersedes"])
    return objective, checks, decisions, superseded, progress


def _fact(record):
    return {key: value for key, value in record.items() if key not in {"sequence", "saved_at", "active"}}


def _preview_text(record):
    # Validate the stored progress fields through the authored update contract.
    if "active" in record:
        raise ValueError(INVALID)
    fact = _fact(record)
    source = record["source"]
    if source is not None:
        fact["source"] = {field: source[field] for field in SOURCE_FIELDS}
    _validate([fact])
    text = " ".join(fact.get("result", fact.get("outcome")).split())
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1] + "…"


def _recent_progress(conn, identities):
    """Select a bounded newest batch window per returned identity in one query."""
    if not identities:
        return {}
    rows = conn.execute("""SELECT b.thread_id,b.first_sequence,b.last_sequence,b.saved_at,
        CASE WHEN length(CAST(b.changes_json AS BLOB))<=? THEN b.changes_json END AS changes_json
        FROM json_each(?) ids CROSS JOIN v2_thread_status_batches b
        WHERE b.rowid IN (SELECT rowid FROM v2_thread_status_batches
            WHERE thread_id=ids.value AND last_sequence IS NOT NULL
            ORDER BY last_sequence DESC LIMIT ?)
        ORDER BY b.thread_id,b.last_sequence DESC""",
        (MAX_BATCH_BYTES * 2, _json(identities), PREVIEW_BATCH_LIMIT))
    progress, next_last, finished = {}, {}, set()
    for row in rows:
        identity = row["thread_id"]
        if identity in finished:
            continue
        try:
            records = json.loads(row["changes_json"])
            first, last, saved = row["first_sequence"], row["last_sequence"], row["saved_at"]
            tags.instant(saved)
            if (type(first) is not int or type(last) is not int or first < 1
                    or not isinstance(records, list) or not records or len(records) != last - first + 1
                    or identity in next_last and last != next_last[identity]
                    or any(not isinstance(record, dict) or type(record.get("sequence")) is not int
                           or record["sequence"] != first + index
                           or record.get("saved_at") != saved
                           or record.get("kind") not in {"objective", "check", "decision", "progress"}
                           for index, record in enumerate(records))):
                raise ValueError(INVALID)
            next_last[identity] = first - 1
            latest = next((record for record in reversed(records) if record["kind"] == "progress"), None)
            if latest is not None:
                finished.add(identity)
                if _preview_text(latest):
                    progress[identity] = latest
        except (*SOURCE_ERRORS, RecursionError):
            # Invalid or incomplete newer data cannot justify older progress.
            finished.add(identity)
    return progress


def list_previews(conn, ledger, rows, role, actor, auth):
    """Optional projection for the exact current operator and ordinary list rows."""
    if role != "operator":
        return {}
    try:
        registry.require_enabled(conn)
        thread_record.operator(ledger, auth)
        identities = []
        for row in rows[:PREVIEW_ROW_LIMIT]:
            identity = row["thread_id"]
            if row["canonical_thread_id"] != identity:
                continue
            try:
                _authorize_read_scope(conn, identity)
                current = conn.execute(registry.CURRENT + " AND t.thread_id=?",
                                       (ledger.composite_stream, identity)).fetchone()
                if (current and current["state"] in ("open", "parked", "finished")
                        and registry.canonical_thread_id(conn, identity) == identity):
                    identities.append(identity)
            except SOURCE_ERRORS:
                continue
        visible = {}
        for identity, record in _recent_progress(conn, list(dict.fromkeys(identities))).items():
            try:
                source = record["source"]
                if source is None or resolve_source(conn, ledger, identity, actor,
                                                    tuple(source[field] for field in SOURCE_FIELDS)) == source:
                    visible[identity] = record
            except SOURCE_ERRORS:
                continue
        thread_record.operator(ledger, auth)
        return visible
    except SOURCE_ERRORS:
        return {}


def confirm_list_previews(conn, ledger, rows, candidates, role, actor, auth):
    selected = [row for row in rows if row["thread_id"] in candidates]
    fresh = list_previews(conn, ledger, selected, role, actor, auth)
    return {identity: _preview_text(record) for identity, record in fresh.items()
            if record == candidates[identity]}


def attach_list_previews(result, previews, args):
    from server import WS_MAX_SIZE

    envelope = {"type": "thread_ledger.thread.list.ok", **result}
    if args.get("request_id") is not None:
        envelope["request_id"] = args["request_id"]
    remaining = WS_MAX_SIZE - len(json.dumps(envelope).encode())
    for row in result["threads"]:
        text = previews.get(row["thread_id"])
        if text:
            cost = len(json.dumps({"status_preview": text}).encode())
            if cost <= remaining:
                row["status_preview"] = text
                remaining -= cost


def _frontier(conn):
    """Physical admission order is independent of filing time and clock precision."""
    try:
        if peer.activation(conn) is None or peer.direct_input_start(conn) is None:
            return None
        route = tags.history_query(conn, f"SELECT coalesce(max(event_id),0) FROM {tags.ROUTE_TABLE}").fetchone()[0]
        tell = conn.execute(f"SELECT coalesce(max(rowid),0) FROM {peer.TELL_TABLE}").fetchone()[0]
        positions = dict(conn.execute("""SELECT source,position FROM v2_thread_filing_state
            WHERE subject_stream='' AND subject_id=''"""))
        return {"routes": max(route, positions.get("routes", 0)),
                "receipts": tags.send_receipt_high_water(conn),
                peer.TELL_CURSOR: max(tell, positions.get(peer.TELL_CURSOR, 0))}
    except SOURCE_ERRORS:
        return None


def _receipt(identity, row):
    first, last = row["first_sequence"], row["last_sequence"]
    return {"thread_id": identity, "first_sequence": first, "last_sequence": last,
            "changed": last - first + 1 if first is not None else 0}


def update(conn, ledger, args, role, actor, generation):
    if set(args) - TRANSPORT_FIELDS != {"thread_id", "key", "changes"}:
        raise ValueError(INVALID)
    identity, key = args["thread_id"], args["key"]
    authorize_write(conn, ledger, identity, role, actor, generation)
    if (not isinstance(key, str) or not re.fullmatch(r"[^\s]{1,120}", key)
            or tags.REASON_CONTROL.search(key)):
        raise ValueError(INVALID)
    digest = _validate(args["changes"])
    prior = conn.execute("""SELECT * FROM v2_thread_status_batches
        WHERE thread_id=? AND retry_key=?""", (identity, key)).fetchone()
    if prior:
        if (prior["writer"], prior["generation"], prior["digest"]) != (actor, generation, digest):
            raise ValueError("thread_status_key_conflict")
        return _receipt(identity, prior)
    records, _ = _history(conn, identity)
    objective, checks, decisions, superseded, progress = _fold(records)
    if (objective is None and any(change["kind"] != "mark" for change in args["changes"])
            and not any(change["kind"] == "objective" for change in args["changes"])):
        raise ValueError("thread_status_objective_required")
    saved_at = tags.timestamp()
    frontier = _frontier(conn)
    previous = records[-1]["sequence"] if records else 0
    changes = []
    marks = {}
    for change in args["changes"]:
        if change["kind"] == "mark":
            marks[_source_identity(change["source"])] = change["classification"]
            continue
        fact = dict(change)
        source = fact.get("source")
        if source is not None:
            fact["source"] = resolve_source(conn, ledger, identity, actor, _source_identity(source))
            if fact["source"] is None:
                raise ValueError("thread_status_source_unavailable")
        else:
            fact["source"] = None
        kind = fact["kind"]
        if kind == "decision":
            if any(_fact(record) == fact for record in decisions.values()):
                continue
            if "supersedes" in fact:
                target = fact["supersedes"]
                if target not in decisions or target in superseded:
                    raise ValueError("thread_status_decision_invalid")
                replaced = decisions[target]["source"]
                subject = tuple(replaced[field] for field in SOURCE_FIELDS)
                if resolve_source(conn, ledger, identity, actor, subject) != replaced:
                    raise ValueError("thread_status_source_unavailable")
                superseded.add(target)
        else:
            current = (objective if kind == "objective" else progress if kind == "progress"
                       else checks.get(fact["check_id"]))
            if current is not None and _fact(current) == fact:
                continue
        changes.append(dict(fact, sequence=previous + len(changes) + 1, saved_at=saved_at))
    authorize_write(conn, ledger, identity, role, actor, generation)
    enforcement.record_lead(conn, ledger, identity, actor, generation, marks, changes, records)
    first = previous + 1 if changes else None
    last = previous + len(changes) if changes else None
    conn.execute("""INSERT INTO v2_thread_status_batches VALUES (?,?,?,?,?,?,?,?,?,?)""",
                 (identity, key, actor, generation, digest, first, last, saved_at,
                  _json(frontier), _json(changes)))
    return _receipt(identity, {"first_sequence": first, "last_sequence": last})


def _operator_route(conn, row):
    return tags.history_query(conn, f"""SELECT event_id,operator_origin,actor_stream_id FROM {tags.ROUTE_TABLE}
        WHERE stream_id=? AND input_identity=? AND route_id=?""",
        (row["subject_stream"], row["subject_id"], row["pointer"]["route_id"])).fetchone()


def _input_position(conn, row):
    if row["subject_kind"] == "operator_message":
        route = _operator_route(conn, row)
        return ("routes", route["event_id"]) if route else None
    pointer = row["pointer"]
    if type(pointer.get("tell_rowid")) is int:
        return peer.TELL_CURSOR, pointer["tell_rowid"]
    if type(pointer.get("receipt_rowid")) is int:
        return "receipts", pointer["receipt_rowid"]
    return None


def _message_count(conn, ledger, identity, actor, frontier, saved_at):
    if frontier is None or tags.setting(conn, tags.FILING) != "on":
        return None
    try:
        current = _frontier(conn)
        positions = dict(conn.execute("""SELECT source,position FROM v2_thread_filing_state
            WHERE subject_stream='' AND subject_id=''"""))
        if current is None or any(positions.get(source, 0) < position or position < frontier[source]
                                  for source, position in current.items()):
            return None
        # A committed tell can advance the filing cursor before the input proof
        # arrives. An unsettled occurrence after the save leaves coverage unknown.
        if conn.execute(f"""SELECT 1 FROM v2_thread_filing_state f
                LEFT JOIN {peer.TELL_TABLE} t ON t.tell_id=f.subject_id
                WHERE f.source=? AND (t.rowid IS NULL OR t.rowid>?) LIMIT 1""",
                (peer.TELL_WAIT, frontier[peer.TELL_CURSOR])).fetchone():
            return None
        if conn.execute("""SELECT 1 FROM v2_thread_public_filing_wait w
                JOIN v2_thread_public_appends a ON a.request_id=w.request_id
                WHERE a.thread_id=? LIMIT 1""", (identity,)).fetchone():
            return None
        # SQLite may reuse a deleted tell rowid. A later operator delivery
        # behind the saved frontier cannot prove its place in the read.
        if conn.execute(f"""SELECT 1 FROM {peer.TELL_TABLE} WHERE rowid<=? AND created_at>?
                AND json_extract(reply,'$.delivery.sender_kind')='operator' LIMIT 1""",
                (frontier[peer.TELL_CURSOR], tags.instant(saved_at).timestamp())).fetchone():
            return None
        seen = set()
        for row in _rows(conn, identity, actor, kinds=("operator_message", "direct_message")):
            subject = tuple(row[field] for field in SOURCE_FIELDS)
            if row["author"] != "operator":
                continue
            position = _input_position(conn, row)
            if position is None:
                return None
            source, sequence = position
            if sequence > frontier[source]:
                if _resolve_row(conn, ledger, actor, row) is None:
                    return None
                seen.add(subject)
        return len(seen)
    except SOURCE_ERRORS:
        return None


def read(conn, ledger, args, role, actor, generation, auth):
    from server import WS_MAX_SIZE

    if not {"thread_id"} <= set(args) - TRANSPORT_FIELDS <= {"thread_id", "before", "decisions"}:
        raise ValueError(INVALID)
    identity = args["thread_id"]
    authorize_read(conn, ledger, identity, role, actor, generation, auth)
    before = args.get("before")
    if ("before" in args and (type(before) is not int or not 0 < before < 2**63)
            or "decisions" in args and type(args["decisions"]) is not bool):
        raise ValueError(INVALID)
    records, frontiers = _history(conn, identity)
    objective, checks, decisions, superseded, progress = _fold(records)
    subjects = {tuple(record["source"][field] for field in SOURCE_FIELDS)
                for record in records if record["source"] is not None}
    resolved = _resolve_sources(conn, ledger, identity, actor, subjects)
    visible = {}
    for record in records:
        source = record["source"]
        if source is not None:
            subject = tuple(source[field] for field in SOURCE_FIELDS)
            if resolved.get(subject) != source:
                continue
        item = dict(record)
        if item["kind"] == "decision":
            item["active"] = item["sequence"] not in superseded
        visible[item["sequence"]] = item

    def present(record):
        return visible.get(record["sequence"]) if record else None

    current = {"objective": present(objective),
               "checks": [visible[item["sequence"]] for item in checks.values() if present(item)],
               "decisions": [visible[sequence] for sequence in reversed(decisions)
                             if sequence not in superseded and sequence in visible][:2],
               "progress": present(progress)}
    last = next(reversed(visible.values()), None)
    count = (_message_count(conn, ledger, identity, actor, frontiers[last["sequence"]], last["saved_at"])
             if last and len(visible) == len(records) else None)
    freshness = {"objective_present": None if objective and not current["objective"] else objective is not None,
                 "last_visible_save_at": last["saved_at"] if last else None,
                 "progress_at": current["progress"]["saved_at"] if current["progress"] else None,
                 "operator_messages_since_save": count}
    candidates = [item for seq, item in reversed(visible.items())
                  if (before is None or seq < before) and (not args.get("decisions") or item["kind"] == "decision")]
    result = {"thread_id": identity, "current": current, "freshness": freshness,
              "events": [], "next_before": None}
    if role in {"desk", "seat"} and before is None and enforcement.enabled(conn):
        result["pending"] = enforcement.pending(conn, ledger, identity, actor, records)

    def frame_size():
        envelope = {"type": "thread_ledger.thread.status.ok", **result}
        if args.get("request_id") is not None:
            envelope["request_id"] = args["request_id"]
        return len(json.dumps(envelope).encode())

    # Never split a record or return a continuation that skips it.
    for item in candidates[:PAGE_SIZE]:
        result["events"].append(item)
        result["next_before"] = item["sequence"] if len(result["events"]) < len(candidates) else None
        while result.get("pending") and frame_size() > WS_MAX_SIZE:
            result["pending"].pop()
        if frame_size() > WS_MAX_SIZE:
            result["events"].pop()
            if not result["events"]:
                raise ValueError("thread_status_frame_limit")
            result["next_before"] = result["events"][-1]["sequence"]
            break
    while result.get("pending") and frame_size() > WS_MAX_SIZE:
        result["pending"].pop()
    if frame_size() > WS_MAX_SIZE:
        raise ValueError("thread_status_frame_limit")
    authorize_read(conn, ledger, identity, role, actor, generation, auth)
    return result



def confirm(conn, ledger, identity, role, actor, generation, auth, result):
    authorize_read(conn, ledger, identity, role, actor, generation, auth)
    current = result["current"]
    records = [current["objective"], current["progress"], *current["checks"],
               *current["decisions"], *result["events"]]
    sources = {}
    for record in records:
        if record and record["source"] is not None:
            source = record["source"]
            subject = tuple(source[field] for field in SOURCE_FIELDS)
            sources[subject] = source
    verified = _resolve_sources(conn, ledger, identity, actor, sources)
    if any(verified.get(subject) != saved for subject, saved in sources.items()):
        raise ValueError("thread_status_source_unavailable")
    if result.get("pending"):
        fresh = enforcement.pending(conn, ledger, identity, actor, _history(conn, identity)[0])
        result["pending"] = [item for item in result["pending"] if item in fresh]
    authorize_read(conn, ledger, identity, role, actor, generation, auth)
