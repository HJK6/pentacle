"""Authored thread facts and their source-checked history."""

from contextlib import nullcontext
import hashlib
import logging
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

log = logging.getLogger(__name__)

READ = "thread.status"
UPDATE = "thread.update"
ACTIONS = frozenset({READ, UPDATE})
MAX_BATCH_BYTES = 16 * 1024
MAX_TEXT = 500
PAGE_SIZE = 25
PREVIEW_ROW_LIMIT = 64
PREVIEW_BATCH_LIMIT = 12
# Complex optional sources use the unchanged exact resolver on a small fixed window.
PREVIEW_COMPLEX_SOURCE_LIMIT = 4
PREVIEW_CHARS = 160
SOURCE_FIELDS = ("subject_kind", "subject_stream", "subject_id")
TRANSPORT_FIELDS = {"type", "request_id", "msg_id", "client", "from_stream_id", "stream_token",
                    "_auth_context", "_client_websocket"}
UNAUTHORIZED = "thread_ledger_unauthorized"
INVALID = "thread_status_invalid"
SOURCE_ERRORS = (RetentionError, sqlite3.Error, OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError)


LABELS = frozenset({"decision", "objective", "query"})
ACTIVATION = "thread.status.enforcement.activation"
TABLE = "v2_thread_status_coverage"
INPUT_KINDS = ("operator_message", "direct_message")
COVERAGE_KINDS = (*INPUT_KINDS, "answer", "report")


def initialize(conn):
    _initialize_coverage(conn)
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
            if not isinstance(change["classification"], str) or change["classification"] not in LABELS:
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
    return _resolve_visible_row(conn, ledger, row)


def _resolve_visible_row(conn, ledger, row):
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
        return _matched_source(row, entry)
    except SOURCE_ERRORS:
        return None


def _matched_source(row, entry):
    subject = tuple(row[field] for field in SOURCE_FIELDS)
    if (entry is None or entry.missing or entry.subject != subject or entry.kind != row["entry_kind"]
            or entry.author != row["author"]
            or tags.timestamp(tags.instant(entry.happened_at)) != row["happened_at"]
            or not isinstance(row["pointer"], dict)
            or any(row["pointer"].get(field) != value for field, value in entry.pointer.items())):
        return None
    return dict(zip(SOURCE_FIELDS, subject), happened_at=row["happened_at"])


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
    """Probe the newest batch, then a bounded older window only when needed."""
    if not identities:
        return {}

    def batches(selected, limit, offset):
        return conn.execute("""SELECT b.thread_id,b.first_sequence,b.last_sequence,b.saved_at,
            CASE WHEN length(CAST(b.changes_json AS BLOB))<=? THEN b.changes_json END AS changes_json
            FROM json_each(?) ids CROSS JOIN v2_thread_status_batches b
            WHERE b.rowid IN (SELECT rowid FROM v2_thread_status_batches
                WHERE thread_id=ids.value AND last_sequence IS NOT NULL
                ORDER BY last_sequence DESC LIMIT ? OFFSET ?)
            ORDER BY b.thread_id,b.last_sequence DESC""",
            (MAX_BATCH_BYTES * 2, _json(selected), limit, offset))

    progress, next_last, finished = {}, {}, set()

    def consume(rows):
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

    consume(batches(identities, 1, 0))
    older = [identity for identity, last in next_last.items() if last and identity not in finished]
    if older:
        consume(batches(older, PREVIEW_BATCH_LIMIT - 1, 1))
    return progress


def _preview_scope(conn, ledger, identities):
    # The base inventory already supplied titles. Recheck only current state,
    # canonical membership, composite and the ordinary audience in one statement.
    return {row[0] for row in conn.execute(f"""WITH membership AS (
        SELECT e.thread_id,e.operation,max(e.sequence)
        FROM v2_thread_lifecycle_events l CROSS JOIN v2_thread_events e USING(sequence)
        WHERE e.operation IN ('merged','merge_undo_open','merge_undo_finished') GROUP BY e.thread_id
      )
      SELECT t.thread_id FROM json_each(?) ids CROSS JOIN v2_threads t ON t.thread_id=ids.value
      WHERE t.stream_id=? AND {thread_home.VISIBLE_THREAD}
        AND EXISTS (SELECT 1 FROM v2_thread_events e WHERE e.thread_id=t.thread_id AND e.operation='opened')
        AND NOT EXISTS (SELECT 1 FROM v2_thread_direct_starts d WHERE d.thread_id=t.thread_id)
        AND NOT EXISTS (SELECT 1 FROM membership m WHERE m.thread_id=t.thread_id AND m.operation='merged')""",
        (_json(identities), ledger.composite_stream))}


def _preview_members(conn, actor, requested):
    """Check only the requested source subjects, using the timeline membership rules."""
    from thread_answer import STOP
    from thread_ledger import _entry_out

    if not requested:
        return {}
    # Lifecycle events are sparse; the latest merge/undo for a physical source
    # supplies the same canonical membership used by the ordinary timeline.
    rows = conn.execute(f"""WITH wanted AS (
        SELECT json_extract(value,'$[0]') AS thread_id,
               json_extract(value,'$[1]') AS subject_kind,
               json_extract(value,'$[2]') AS subject_stream,
               json_extract(value,'$[3]') AS subject_id FROM json_each(?)
      ), merged AS (
        SELECT e.thread_id,e.operation,l.survivor_id,max(e.sequence)
        FROM v2_thread_lifecycle_events l CROSS JOIN v2_thread_events e USING(sequence)
        WHERE e.operation IN ('merged','merge_undo_open','merge_undo_finished') GROUP BY e.thread_id
      ), owned AS (
        SELECT thread_id,survivor_id FROM merged WHERE operation='merged'
      )
      SELECT w.thread_id AS preview_thread,e.* FROM wanted w
      CROSS JOIN v2_thread_entries e USING(subject_kind,subject_stream,subject_id)
      WHERE e.source_missing=0 AND e.opening_words!='Private thread source'
        AND CASE WHEN json_valid(e.pointer_json) THEN json_type(e.pointer_json)='object' ELSE 0 END
        AND {organization.VISIBLE_SOURCE} AND {thread_home.VISIBLE_SUBJECT}
        AND NOT EXISTS (SELECT 1 FROM v2_thread_direct_attempts a
            WHERE a.stream_id IN (e.subject_stream,e.author,
                json_extract(CASE WHEN json_valid(e.pointer_json) THEN e.pointer_json END,'$.asker')))
        AND NOT EXISTS (SELECT 1 FROM {tags.ROUTE_TABLE} denied
            WHERE e.subject_kind='operator_message' AND denied.stream_id=e.subject_stream
              AND denied.input_identity=e.subject_id AND denied.error_code=?)
        AND (
          (e.subject_kind!='thread_event' AND EXISTS (SELECT 1 FROM v2_thread_tags t
            WHERE t.subject_kind=e.subject_kind AND t.subject_stream=e.subject_stream AND t.subject_id=e.subject_id
              AND t.target_kind='thread' AND t.retired_at IS NULL
              AND (t.target_id=w.thread_id OR t.target_id IN (SELECT thread_id FROM owned WHERE survivor_id=w.thread_id))))
          OR (e.subject_kind='thread_event' AND e.subject_stream='' AND EXISTS (SELECT 1 FROM v2_thread_events x
            WHERE x.sequence=CAST(e.subject_id AS INTEGER) AND CAST(x.sequence AS TEXT)=e.subject_id
              AND (x.thread_id=w.thread_id OR x.thread_id IN (SELECT thread_id FROM owned WHERE survivor_id=w.thread_id))))
          OR (e.subject_kind='operator_message' AND EXISTS (SELECT 1 FROM {tags.ROUTE_TABLE} r
            WHERE r.stream_id=e.subject_stream AND r.input_identity=e.subject_id AND r.route_id GLOB 'thread-route-*'
              AND (r.routing_state='queued' OR json_extract(CASE WHEN json_valid(r.route_json) THEN r.route_json END,'$.admission_mode')='thread_v2')
              AND (r.stream_id='thread:'||w.thread_id OR r.stream_id IN
                   (SELECT 'thread:'||thread_id FROM owned WHERE survivor_id=w.thread_id))))
        )""", (_json(requested), actor, STOP))
    result = {}
    for raw in rows:
        try:
            row = _entry_out(raw)
            if any(thread_direct.reserved_name(stream) for stream in
                   (row["subject_stream"], row["author"], row["pointer"].get("asker"))):
                continue
            result[row.pop("preview_thread")] = row
        except SOURCE_ERRORS:
            continue
    return result


def _preview_source_proofs(conn, ledger, rows):
    """Batch remote question and operator receipt reads; never call Git here."""
    questions = {row["subject_id"] for row in rows.values() if row["subject_kind"] in tags.QUESTION_KINDS}
    operators = {(row["subject_stream"], row["subject_id"]) for row in rows.values()
                 if row["subject_kind"] == "operator_message"}
    question_rows = {}
    if questions:
        try:
            with tags.open_questions(ledger.questions_path) as db:
                question_rows = {row["question_id"]: row for row in db.execute(f"""SELECT * FROM {tags.QUESTION_TABLE}
                    WHERE question_id IN (SELECT value FROM json_each(?))""", (_json(sorted(questions)),))}
        except SOURCE_ERRORS:
            pass
    routes = {}
    if operators:
        try:
            for route in tags.history_query(conn, f"""SELECT r.* FROM json_each(?) ids CROSS JOIN {tags.ROUTE_TABLE} r
                ON r.stream_id=json_extract(ids.value,'$[0]') AND r.input_identity=json_extract(ids.value,'$[1]')""",
                (_json(sorted(operators)),)):
                key = route["stream_id"], route["input_identity"]
                routes.setdefault(key, []).append(route)
        except SOURCE_ERRORS:
            pass
    proven = {}
    complex_count = 0
    for identity, row in rows.items():
        try:
            kind, stream, key = (row[field] for field in SOURCE_FIELDS)
            if kind in tags.QUESTION_KINDS:
                question = question_rows.get(key)
                entry = tags.private_entry(tags.question_entry(question) if kind == "question" else tags.answer_entry(question))
                proof = _matched_source(row, entry)
            elif kind == "operator_message":
                matches = routes.get((stream, key), [])
                if len(matches) != 1:
                    continue
                route = matches[0]
                if (route["route_id"] != row["pointer"].get("route_id") or route["operator_origin"] != OPERATOR_ORIGIN
                        or not str(route["actor_stream_id"] or "").removeprefix("operator:")):
                    continue
                proof = _matched_source(row, tags.operator_entry(route))
            elif kind == "spec_change" or complex_count >= PREVIEW_COMPLEX_SOURCE_LIMIT:
                continue
            else:
                complex_count += 1
                proof = _resolve_visible_row(conn, ledger, row)
            if proof is not None:
                proven[identity] = proof
        except SOURCE_ERRORS:
            continue
    return proven


def list_previews(conn, ledger, rows, role, actor, auth):
    """Optional projection for the exact current operator and ordinary list rows."""
    if role != "operator":
        return {}
    try:
        registry.require_enabled(conn)
        thread_record.operator(ledger, auth)
        identities = [row["thread_id"] for row in rows[:PREVIEW_ROW_LIMIT]
                      if row["canonical_thread_id"] == row["thread_id"]
                      and row["state"] in ("open", "parked", "finished")]
        recent = _recent_progress(conn, list(dict.fromkeys(identities)))
        if not recent:
            return {}
        scoped = _preview_scope(conn, ledger, list(recent))
        requested = [[identity, *(record["source"][field] for field in SOURCE_FIELDS)]
                     for identity, record in recent.items() if identity in scoped and record["source"] is not None
                     and record["source"]["subject_kind"] != "spec_change"]
        members = _preview_members(conn, actor, requested)
        proven = _preview_source_proofs(conn, ledger, members)
        return {identity: record for identity, record in recent.items() if identity in scoped
                and (record["source"] is None or proven.get(identity) == record["source"])}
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
    record_lead(conn, ledger, identity, actor, generation, marks, changes, records)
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
    if role in {"desk", "seat"} and before is None and enabled(conn):
        result["pending"] = pending(conn, ledger, identity, actor, records)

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
        fresh = pending(conn, ledger, identity, actor, _history(conn, identity)[0])
        result["pending"] = [item for item in result["pending"] if item in fresh]
    authorize_read(conn, ledger, identity, role, actor, generation, auth)


def _initialize_coverage(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        thread_id TEXT NOT NULL,
        subject_kind TEXT NOT NULL,
        subject_stream TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        classification TEXT,
        writer_kind TEXT,
        writer_stream TEXT,
        writer_generation TEXT,
        reminder_claim TEXT,
        PRIMARY KEY(thread_id,subject_kind,subject_stream,subject_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_status_setting_audit (
        audit_id INTEGER PRIMARY KEY, actor TEXT NOT NULL, actor_generation TEXT,
        old_value TEXT NOT NULL, new_value TEXT NOT NULL, ruling_message_id TEXT UNIQUE,
        reason TEXT NOT NULL, created_at TEXT NOT NULL)""")


def record_setting(conn, actor, generation, value, reference=None, reason="Direct operator setting"):
    conn.execute("""INSERT INTO v2_thread_status_setting_audit
        (actor,actor_generation,old_value,new_value,ruling_message_id,reason,created_at)
        VALUES (?,?,?,?,?,?,?)""", (actor, generation, tags.setting(conn, tags.STATUS_ENFORCEMENT),
                                    value, reference, reason, tags.timestamp()))


def authorize_desk_setting(conn, ledger, args, actor, generation):
    """Record a new ruling, or recognize its exact current retry without mutation."""
    reference, reason = args.get("ruling_message_id"), args.get("reason")
    if not isinstance(reference, str) or not reference.strip() or not isinstance(reason, str) or not reason.strip():
        raise ValueError("thread_ledger_unauthorized")
    try:
        approved = organization._operator_reference(conn, ledger, reference, actor, registered=True)
    except (AttributeError, *SOURCE_ERRORS):
        approved = False
    if not approved:
        raise ValueError("thread_ledger_unauthorized")
    value = tags.setting_value(tags.STATUS_ENFORCEMENT, args.get("value"))
    reason = reason.strip()
    prior = conn.execute("""SELECT * FROM v2_thread_status_setting_audit WHERE ruling_message_id=?""",
                         (reference,)).fetchone()
    if prior:
        latest = conn.execute("SELECT max(audit_id) FROM v2_thread_status_setting_audit").fetchone()[0]
        if (prior["audit_id"] != latest or (prior["actor"], prior["actor_generation"], prior["new_value"], prior["reason"])
                != (actor, generation, value, reason) or tags.setting(conn, tags.STATUS_ENFORCEMENT) != value):
            raise ValueError("thread_status_setting_conflict")
        return False
    record_setting(conn, actor, generation, value, reference, reason)
    return True


def enabled(conn):
    return tags.setting(conn, tags.STATUS_ENFORCEMENT) == "on"


def activate(conn):
    frontier = _frontier(conn)
    if frontier is None:
        raise ValueError("thread_status_enforcement_source_unavailable")
    conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (ACTIVATION, json.dumps({"saved_at": tags.timestamp(), "frontier": frontier}, sort_keys=True)))


def activation(conn):
    if not enabled(conn):
        return None
    row = conn.execute("SELECT v FROM kv WHERE k=?", (ACTIVATION,)).fetchone()
    return json.loads(row[0]) if row else None


def require_desk(conn, ledger, inputs, actor, generation):
    if any(isinstance(value, dict) and "status_by_thread" in value for value in inputs.values()):
        desk = ledger.composite.owed.binding(conn)
        if (desk.get("stream_id"), desk.get("generation")) != (actor, generation):
            raise ValueError("assistant_classify_provenance_unverified")


def ordinary_scope(conn, ledger, identity):
    if (not enabled(conn) or tags.setting(conn, tags.APPEND_V2) != "on"
            or tags.setting(conn, tags.EVOLUTION) != "off"):
        return False
    try:
        registry.require_enabled(conn)
        thread_home.require_ordinary(conn, identity)
        if thread_direct.audience(conn, identity) is not None:
            return False
        current = registry._show(conn, ledger.composite_stream, identity)
        return (current["state"] == "open" and current["canonical_thread_id"] == identity
                and current["merged_into"] is None
                and organization._home_filing_sources(conn, ledger, identity) == [identity])
    except SOURCE_ERRORS:
        return False


def _eligible(conn, ledger, thread_id, actor, row, start):
    if row["subject_kind"] in INPUT_KINDS:
        if row["author"] != "operator":
            return None
        try:
            position = _input_position(conn, row)
            if position is not None and position[0] == "receipts":
                from store import _send_is_alias

                receipts = tags.receipt_rows(conn, row["subject_id"], row["subject_stream"]).fetchall()
                landed = next((receipt for receipt in receipts if receipt["receipt_rowid"] == position[1]), None)
                if not landed or not tags.direct_receipt(landed) or not landed["receipt_id"] or _send_is_alias(landed):
                    return None
                claims = [receipt["receipt_rowid"] for receipt in receipts
                          if receipt["actor_trusted"] == 1 and receipt["actor_stream_id"] == landed["actor_stream_id"]]
                position = ("receipts", min(claims)) if claims else None
            elif position is not None and position[0] != "routes":
                # A tell's earliest durable reservation, rather than its later
                # landed timestamp, fixes which side of activation it belongs to.
                from thread_peer_ingress import retained_tell
                receipt = retained_tell(conn, row["pointer"]["tell_id"], row["pointer"].get("receipt_source"))
                if (receipt is None or receipt["filing_rowid"] != position[1]
                        or receipt["created_at"] <= tags.instant(start["saved_at"]).timestamp()):
                    return None
            if position is not None and position[1] > start["frontier"][position[0]]:
                return _resolve_row(conn, ledger, actor, row)
        except SOURCE_ERRORS:
            return None
        return None
    if tags.instant(row["happened_at"]) <= tags.instant(start["saved_at"]):
        return None
    source = _resolve_row(conn, ledger, actor, row)
    if source is None:
        return None
    if row["subject_kind"] == "answer":
        from thread_milestones import _question_page, _review
        question = _question_page(ledger, [row]).get(row["subject_id"])
        try:
            result = _review(conn, ledger, row, question, thread_id)
            if result and result["kind"] == "design_result" and result["outcome"] == "approved":
                return source
        except SOURCE_ERRORS:
            return None
    elif row["subject_kind"] == "report":
        from thread_source_events import report_source, report_entry
        report = report_source(conn, row["subject_id"])
        entry = report_entry(report)
        if (report and entry and entry.kind == "report" and entry.detail == "done"
                and report["provenance_version"] == "v1" and report["session_generation"]
                and report["session_generation"] == report["provenance_generation"]
                and entry.subject == tuple(row[field] for field in ("subject_kind", "subject_stream", "subject_id"))):
            return source
    return None


def eligible_source(conn, ledger, thread_id, actor, subject):
    start = activation(conn)
    if start is None:
        return None
    rows = _rows(conn, thread_id, actor, subjects=[subject])
    if not rows:
        return None
    return _eligible(conn, ledger, thread_id, actor, rows[0], start)


def _mark(conn, thread_id, subject, classification, writer_kind, actor, generation):
    conn.execute(f"""INSERT INTO {TABLE}
        (thread_id,subject_kind,subject_stream,subject_id,classification,writer_kind,writer_stream,writer_generation)
        VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(thread_id,subject_kind,subject_stream,subject_id) DO UPDATE SET
            classification=excluded.classification,writer_kind=excluded.writer_kind,
            writer_stream=excluded.writer_stream,writer_generation=excluded.writer_generation
        WHERE excluded.writer_kind='lead' OR {TABLE}.writer_kind IS NOT 'lead'""",
        (thread_id, *subject, classification, writer_kind, actor, generation))


def file_desk_labels(conn, ledger, subject, hints, actor, generation):
    if not enabled(conn):
        return
    conn.execute("SAVEPOINT thread_status_desk_labels")
    try:
        for identity, label in hints.items():
            if ordinary_scope(conn, ledger, identity) and eligible_source(conn, ledger, identity, actor, subject):
                _mark(conn, identity, subject, label, "desk", actor, generation)
    except Exception:
        conn.execute("ROLLBACK TO thread_status_desk_labels")
        log.warning("thread status desk coverage unavailable", exc_info=True)
    finally:
        conn.execute("RELEASE thread_status_desk_labels")


def _fact_labels(records):
    labels = {}
    for record in records:
        source = record["source"]
        kind = record["kind"]
        if source is not None and kind in {"objective", "check", "decision"}:
            subject = tuple(source[field] for field in SOURCE_FIELDS)
            labels.setdefault(subject, set()).add("objective" if kind == "check" else kind)
    return labels


def record_lead(conn, ledger, identity, actor, generation, marks, accepted, history):
    if not enabled(conn):
        if marks:
            raise ValueError("thread_status_enforcement_disabled")
        return
    facts = _fact_labels([*history, *accepted])
    for subject, label in marks.items():
        if not eligible_source(conn, ledger, identity, actor, subject):
            raise ValueError("thread_status_source_unavailable")
        if subject in facts and label not in facts[subject]:
            raise ValueError("thread_status_mark_conflict")
    for record in accepted:
        if record["kind"] not in {"objective", "check", "decision"} or record["source"] is None:
            continue
        subject = tuple(record["source"][field] for field in SOURCE_FIELDS)
        if eligible_source(conn, ledger, identity, actor, subject):
            label = "objective" if record["kind"] == "check" else record["kind"]
            _mark(conn, identity, subject, label, "lead", actor, generation)
    for subject, label in marks.items():
        _mark(conn, identity, subject, label, "lead", actor, generation)


def pending(conn, ledger, identity, actor, history, *, subjects=None, unclaimed=False, available=None):
    if not ordinary_scope(conn, ledger, identity):
        return []
    start = activation(conn)
    if start is None:
        return []
    facts = _fact_labels(history)
    marks = {tuple(row[field] for field in SOURCE_FIELDS): row
             for row in conn.execute(f"SELECT * FROM {TABLE} WHERE thread_id=?", (identity,))}
    result = []
    for row in _rows(conn, identity, actor, kinds=COVERAGE_KINDS, subjects=list(subjects) if subjects is not None else None):
        subject = tuple(row[field] for field in SOURCE_FIELDS)
        if subjects is not None and subject not in subjects:
            continue
        mark = marks.get(subject)
        if unclaimed and mark is not None and mark["reminder_claim"]:
            continue
        label = mark["classification"] if mark is not None else None
        if label == "query" or label in facts.get(subject, ()):
            continue
        source = _eligible(conn, ledger, identity, actor, row, start)
        if source is not None and (available is None or available(row)):
            result.append({"source": source, "classification": label,
                           "missing_action": f"save_{label}" if label else "classify"})
            if subjects is None and len(result) == 10:
                break
    return result


def card_exempt(conn, ledger, stream, generation):
    from thread_ledger import _actor_role

    if not enabled(conn) or not generation:
        return False
    identity = thread_leads.lead_thread_of(conn, stream)
    if identity is None:
        return False
    try:
        role, actor, current_generation = _actor_role(conn, ledger.composite, ledger.server,
            {"token_verified": True, "stream_id": stream, "session_generation": generation})
        authorize_write(conn, ledger, identity, role, actor, current_generation)
        return True
    except SOURCE_ERRORS:
        return False


CARD_EXEMPT = "thread_status_card_exempt"


def legacy_generation(conn, ledger, stream):
    from store_assistant_binding import _seat_conn

    if not ledger or not ledger.available or not enabled(conn):
        return None
    seat = _seat_conn(conn, stream)
    return seat.get("session_generation") if seat and seat["status"] == "open" else None


def check_legacy_card(ledger, owner, conn, tell_id, delivery):
    from sessions import VerbError

    row = conn.execute("SELECT lease_owner,delivered_at,terminal_at FROM v2_outbound_notices WHERE tell_id=?",
                       (tell_id,)).fetchone()
    if (row is None or row["lease_owner"] != owner or row["delivered_at"] or row["terminal_at"]
            or card_exempt(conn, ledger, delivery["to_stream_id"], delivery["notification_answer_generation"])):
        raise VerbError(CARD_EXEMPT, CARD_EXEMPT, phase="not_started")
