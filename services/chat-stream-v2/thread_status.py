"""Authored thread facts and their source-checked history."""

from contextlib import nullcontext
import hashlib
import json
import re
import sqlite3

from _shared.advisor_rule import OPERATOR_ORIGIN
from retention import RetentionError
import store_lifecycle_authority
import store_work_lanes
import thread_composite
import thread_direct
import thread_duties
import thread_home
import thread_leads
import thread_organization as organization
import thread_peer_ingress as peer
import thread_record
import thread_registry as registry
import thread_tags as tags
import thread_status_enforcement as enforcement
import thread_points as points
import thread_review as review

READ = "thread.status"
UPDATE = "thread.update"
ACTIONS = frozenset({READ, UPDATE, points.READ})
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


class StaleCompletion(ValueError):
    """Only the public source identity is useful for a corrected save."""

    WORDS = ("A newer message waits in this thread, answer it first. Nothing was saved. latest_source names that message. "
             'After your answer, use it as the source of the outcome with "done": true. To save now, leave out "done".')

    def __init__(self, subject):
        super().__init__("thread_revision_conflict")
        self.latest_source = dict(zip(SOURCE_FIELDS, subject, strict=True))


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
    mark_sources = {}
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError(INVALID)
        kind = change.get("kind")
        fields = set(change) - {"kind", "source"}
        if "home" in fields and isinstance(kind, str) and kind in points.CHANGES:
            points.validate_home(change["home"])
            fields -= {"home"}
        if "supersedes" in fields and (type(change["supersedes"]) is not int
                                       or not 0 < change["supersedes"] < 2**63):
            raise ValueError(INVALID)
        if kind == "objective" and fields == {"text"}:
            key = ("objective",)
            texts = fields
        elif kind == "check" and {"check_id", "text", "state"} <= fields <= {"check_id", "text", "state", "supersedes"}:
            if (not isinstance(change["check_id"], str) or not tags.GENERIC_ID.fullmatch(change["check_id"])
                    or change["state"] not in ("open", "met")):
                raise ValueError(INVALID)
            key = ("check", change["check_id"])
            texts = {"text"}
        elif kind == "decision" and {"choice"} <= fields <= {"choice", "reason", "supersedes"}:
            key = None
            texts = fields - {"supersedes"}
        elif kind == "idea" and {"text"} <= fields <= {"text", "supersedes"}:
            key = None
            texts = {"text"}
        elif kind == "filing" and set(change) == {"kind", "point", "home"}:
            if type(change["point"]) is not int or not 0 < change["point"] < 2**63:
                raise ValueError(INVALID)
            points.validate_home(change["home"])
            key = ("filing", change["point"])
            texts = ()
        elif kind == "mark" and fields == {"classification"}:
            if not isinstance(change["classification"], str) or change["classification"] not in enforcement.LABELS:
                raise ValueError(INVALID)
            key = None
            texts = ()
        elif kind == "progress" and (fields in ({"result", "next", "owner"}, {"outcome"})
                                     or fields == {"outcome", "done"} and change["done"] is True and change.get("source")):
            key = ("progress",)
            texts = fields - {"done"}
        else:
            raise ValueError(INVALID)
        for field in texts:
            _text(change[field])
        if key is not None:
            if key in singleton:
                raise ValueError(INVALID)
            singleton.add(key)
        source = change.get("source")
        if kind != "filing" and (kind != "progress" or source is not None):
            identity = _source_identity(source)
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
            or not thread_leads.may_act(conn, actor, generation)):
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


def desk_stands_in(conn, ledger, identity, actor, generation):
    """The desk acts for an open thread nobody leads, see `thread_leads.gone`, and that has no change of agent on its way."""
    from thread_replace import pending as replacing

    if (thread_duties.desk(conn, ledger) != {"stream_id": actor, "generation": generation}
            or registry._show(conn, ledger.composite_stream, identity)["state"] != "open" or replacing(conn, identity)):
        return False
    lane = store_work_lanes.open_accountable_lane_conn(conn, identity)
    leads = (thread_leads.current_lead(conn, identity), lane and store_work_lanes.lane_executor_conn(conn, lane))
    return all(thread_leads.gone(conn, lead) for lead in leads)


def authorize_write(conn, ledger, identity, role, actor, generation):
    registry.require_enabled(conn)
    if role == "desk":
        _authorize_read_scope(conn, identity)
        current = registry._show(conn, ledger.composite_stream, identity)
        # After a finish the desk saves as long as something of this thread is still on its list.
        if (current["state"] == "finished" and current["canonical_thread_id"] == identity
                and thread_duties.rows(conn, ledger.composite_stream, identity)
                and thread_composite._sources(conn, ledger, identity)[0] == identity):
            return
        if not desk_stands_in(conn, ledger, identity, actor, generation):
            raise ValueError(UNAUTHORIZED)
    elif role != "seat":
        raise ValueError(UNAUTHORIZED)
    else:
        _require_current_lead(conn, identity, actor, generation)
    if organization.require_home_filing_scope(conn, ledger, identity, actor, generation, role=role)[0] != identity:
        raise ValueError(UNAUTHORIZED)


def _unsaved(conn, ledger, identity, role, actor, records):
    """The messages still to be saved. After a finish the desk saves what is on its list."""
    states = thread_duties.STATES if role == "desk" and thread_duties.rows(conn, ledger.composite_stream, identity) else ("open",)
    merged = role == "desk" and registry.canonical_thread_id(conn, identity) != identity
    return enforcement.pending(conn, ledger, identity, actor, records, states=states, filing=merged)


def _rows(conn, identity, actor, *, subjects=None, kinds=None, own=False):
    from thread_ledger import timeline_rows

    if subjects is not None and not subjects:
        return []
    return timeline_rows(conn, ("thread", identity), actor=actor, subjects=subjects, work=True,
                         own=own, kinds=kinds, limit=len(subjects) if subjects is not None else 2**63 - 1)


def resolve_source(conn, ledger, identity, actor, subject, *, own=False):
    rows = _rows(conn, identity, actor, subjects=[subject], own=own)
    return _resolve_row(conn, ledger, identity, actor, rows[0]) if rows else None


def _resolve_sources(conn, ledger, identity, actor, subjects):
    return {tuple(row[field] for field in SOURCE_FIELDS): _resolve_row(conn, ledger, identity, actor, row)
            for row in _rows(conn, identity, actor, subjects=list(subjects))}


def _resolve_row(conn, ledger, identity, actor, row, *, strict=False):
    from thread_milestones import _visible

    # Rebuild can mark a direct input missing when it has no ordinary landed
    # receipt. Only its filed tell or independently proven claim can stand in.
    recoverable = (row["subject_kind"] == "direct_message" and row["author"] == "operator"
                   and ("tell_rowid" in row["pointer"] or row["detail"] == "unanswered"))
    if not _visible(conn, row, actor, status_thread=identity, allow_missing=recoverable):
        return None
    return _resolve_visible_row(conn, ledger, row, strict=strict)


def _resolve_visible_row(conn, ledger, row, *, strict=False):
    """The source as it stands now, or None. With `strict`, evidence that cannot be read is an error, not an absence."""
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
            if kind == "direct_message" and row["pointer"].get("tell_id"):
                pointer = row["pointer"]
                origin = pointer.get("receipt_source")
                entry = peer.resolve_operator_tell(conn, key, stream, receipt_source=origin)
                if entry is None and peer.retained_tell(conn, pointer["tell_id"], origin) is None:
                    entry = peer.filed_operator_tell(row)
            else:
                entry = tags.resolve(conn, kind, key, stream, question_db=question_db, memory_root=ledger.memory_root)
                if kind == "direct_message" and key.startswith("home-input-"):
                    # The opening files the confirmed receipt, which can follow
                    # another landed row for the same send. Match its exact row.
                    from thread_native import _home_opening
                    for receipt in tags.receipt_rows(conn, key, stream):
                        if (receipt["receipt_rowid"] == row["pointer"].get("receipt_rowid")
                                and receipt["submission_confirmed"] and _home_opening(conn, stream, receipt)):
                            entry = tags.direct_message_entry(conn, receipt)
                            break
                if entry is None and kind == "direct_message" and "receipt_rowid" in row["pointer"]:
                    from thread_native import late_claim_entry
                    entry = late_claim_entry(conn, tags.receipt_rows(conn, key, stream).fetchall())
        return _matched_source(row, entry)
    except SOURCE_ERRORS as exc:
        if strict:
            raise ValueError(enforcement.UNAVAILABLE) from exc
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
    _, latest, superseded, _ = points.fold(records)
    for record in records:
        kind = record["kind"]
        if kind == "objective":
            objective = record
        elif kind == "check":
            if not record.get("idea") and latest[record["check_id"]]["point"] not in superseded:
                checks[record["check_id"]] = record
        elif kind == "progress":
            progress = record
        else:
            decisions[record["sequence"]] = record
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
        # Only a configured front desk starts peer filing. Local threads use direct input.
        if peer.direct_input_start(conn) is None or (
                store_lifecycle_authority.configured(conn) and peer.activation(conn) is None):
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


def _receipt(identity, row, filed):
    first, last = row["first_sequence"], row["last_sequence"]
    return {"thread_id": identity, "first_sequence": first, "last_sequence": last,
            "changed": last - first + 1 if first is not None else 0, "points": filed}


def _merged_filing(conn, ledger, identity, changes):
    """The bound desk can finish this filing, never edit the rest of the absorbed thread."""
    item = thread_duties.filing(conn, ledger.composite_stream, identity)
    if not item:
        raise ValueError(UNAUTHORIZED)
    left = thread_duties.filing_work(conn, ledger, identity, item)
    for change in changes:
        if change["kind"] == "filing":
            if change["point"] not in left.points:
                raise ValueError(UNAUTHORIZED)
            continue
        if change["kind"] == "progress" or "supersedes" in change:
            raise ValueError(UNAUTHORIZED)
        subject = _source_identity(change["source"])
        if subject not in left.messages:
            raise ValueError(UNAUTHORIZED)


def update(conn, ledger, args, role, actor, generation):
    if set(args) - TRANSPORT_FIELDS != {"thread_id", "key", "changes"}:
        raise ValueError(INVALID)
    identity, key = args["thread_id"], args["key"]
    if role == "desk":
        _authorize_read_scope(conn, identity)
        registry.require_enabled(conn)
    else:
        authorize_write(conn, ledger, identity, role, actor, generation)
    if (not isinstance(key, str) or not re.fullmatch(r"[^\s]{1,120}", key)
            or tags.REASON_CONTROL.search(key)):
        raise ValueError(INVALID)
    digest = _validate(args["changes"])
    done = any("done" in change for change in args["changes"])
    if done and role != "seat":
        raise ValueError(UNAUTHORIZED)
    prior = conn.execute("""SELECT * FROM v2_thread_status_batches
        WHERE thread_id=? AND retry_key=?""", (identity, key)).fetchone()
    if prior and (prior["writer"], prior["generation"], prior["digest"]) == (actor, generation, digest):
        if role == "desk":
            # A receipt outlives the filing, but never the desk binding or linked audience.
            thread_composite._sources(conn, ledger, identity)
        return _receipt(identity, prior, points.receipt(conn, identity, key))
    merged = role == "desk" and registry.canonical_thread_id(conn, identity) != identity
    if merged:
        _merged_filing(conn, ledger, identity, args["changes"])
    elif role == "desk":
        authorize_write(conn, ledger, identity, role, actor, generation)
    if prior:
        raise ValueError("thread_status_key_conflict")
    records, _ = _history(conn, identity)
    objective, checks, decisions, _, progress = _fold(records)
    folded = [points.fold(records)]
    if any("supersedes" in change for change in args["changes"]):
        folded.append(points.fold_counted(conn, identity, records))
    ideas = [record for record in records if record.get("idea")]
    if (objective is None and any(change["kind"] not in {"mark", "filing"} for change in args["changes"])
            and not any(change["kind"] == "objective" for change in args["changes"])):
        raise ValueError("thread_status_objective_required")
    saved_at = tags.timestamp()
    frontier = _frontier(conn)
    previous = records[-1]["sequence"] if records else 0
    changes = []
    marks = {}
    facts = {}
    for index, change in enumerate(args["changes"]):
        if change["kind"] == "mark":
            marks[_source_identity(change["source"])] = change["classification"]
            continue
        if change["kind"] == "filing":
            continue
        fact = {key: value for key, value in change.items() if key not in ("home", "done")}
        source = fact.get("source")
        if source is not None:
            # A thread merged into this one keeps its own facts. Nothing is written across.
            fact["source"] = resolve_source(conn, ledger, identity, actor, _source_identity(source), own=True)
            if fact["source"] is None:
                raise ValueError("thread_status_source_unavailable")
        else:
            fact["source"] = None
        kind = fact["kind"]
        sequence = previous + len(changes) + 1
        # Reusing an objective or check ID would silently replace another message's fact.
        if merged and ((kind == "objective" and objective is not None)
                       or (kind == "check" and change["check_id"] in folded[0][1])):
            raise ValueError(UNAUTHORIZED)
        if kind == "decision":
            prior = next((record for record in (*decisions.values(), *changes) if _fact(record) == fact), None)
        elif kind == "idea":
            prior = next((record for record in (*ideas, *changes) if record.get("idea")
                          and _fact(record) == points.idea(fact, record["sequence"])), None)
        else:
            prior = (objective if kind == "objective" else progress if kind == "progress"
                     else checks.get(fact["check_id"]))
            prior = prior if prior is not None and _fact(prior) == fact else None
        if prior is None:
            if "supersedes" in fact:
                # Every child of a split names the parent that was current before this batch.
                target = fact["supersedes"]
                parents = [items[owner[target]] for items, _, replaced, owner in folded
                           if target in owner and owner[target] not in replaced]
                if not parents:
                    raise ValueError("thread_status_decision_invalid")
                if not any(resolve_source(conn, ledger, identity, actor, tuple(parent[field] for field in SOURCE_FIELDS),
                                          own=True) == parent for item in parents for parent in item["sources"]):
                    raise ValueError("thread_status_source_unavailable")
            if kind == "idea":
                fact = points.idea(fact, sequence)
            prior = dict(fact, sequence=sequence, saved_at=saved_at)
            changes.append(prior)
        if kind in points.CHANGES:
            facts[index] = prior
    if not merged:
        authorize_write(conn, ledger, identity, role, actor, generation)
    enforcement.record_lead(conn, ledger, identity, actor, generation, marks, changes, records)
    first = previous + 1 if changes else None
    last = previous + len(changes) if changes else None
    conn.execute("""INSERT INTO v2_thread_status_batches VALUES (?,?,?,?,?,?,?,?,?,?)""",
                 (identity, key, actor, generation, digest, first, last, saved_at,
                  _json(frontier), _json(changes)))
    filed = points.save(conn, ledger, identity, key, actor, generation, args["changes"], facts,
                        [*records, *changes], saved_at, require_home=merged)
    if done:
        import thread_discussion
        source = next(change["source"] for change in args["changes"] if change.get("done"))
        thread_discussion.completion(conn, ledger, identity, actor, source)
    return _receipt(identity, {"first_sequence": first, "last_sequence": last}, filed)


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
    if frontier is None:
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
                if _resolve_row(conn, ledger, identity, actor, row) is None:
                    return None
                seen.add(subject)
        return len(seen)
    except SOURCE_ERRORS:
        return None


def _combined_direct(conn, identity, role, subjects):
    return (role == "operator" and any(s[0] in {"direct_message", "direct_reply"} for s in subjects)
            and len(registry.thread_source_ids(conn, identity)) > 1)


def _display_source(source, combined):
    # Reserve the larger boolean before fitting the frame. Only confirmation
    # on a fresh snapshot may turn it on. Never modify the saved reference.
    if combined and source and source["subject_kind"] in {"direct_message", "direct_reply"}:
        return dict(source, full_text=False)
    return source


def _confirm_links(conn, ledger, identity, auth, records, rows):
    from thread_public_append import timeline_reader

    try:
        read_body, _ = timeline_reader(conn, ledger, identity, auth)
    except SOURCE_ERRORS:
        return
    available = {}
    for record in records:
        source = record and record["source"]
        if not source or "full_text" not in source:
            continue
        subject = tuple(source[field] for field in SOURCE_FIELDS)
        if subject not in available:
            try:
                available[subject] = isinstance(read_body(rows[subject]), str)
            except SOURCE_ERRORS:
                available[subject] = False
        source["full_text"] = available[subject]


def _subjects(records):
    return {tuple(record["source"][field] for field in SOURCE_FIELDS)
            for record in records if record["source"] is not None}


def shown(conn, ledger, identity, actor, records):
    """The facts whose source this reader may still see, by sequence."""
    resolved = _resolve_sources(conn, ledger, identity, actor, _subjects(records))
    return {record["sequence"] for record in records if (source := record["source"]) is None
            or resolved.get(tuple(source[field] for field in SOURCE_FIELDS)) == source}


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
    allowed = shown(conn, ledger, identity, actor, records)
    combined = _combined_direct(conn, identity, role, _subjects(records))
    visible = {}
    for record in records:
        source = record["source"]
        if record["sequence"] not in allowed:
            continue
        item = dict(record, source=_display_source(source, combined))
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
                  if not item.get("idea") and (before is None or seq < before)
                  and (not args.get("decisions") or item["kind"] == "decision")]
    result = {"thread_id": identity, "current": current, "freshness": freshness,
              "events": [], "next_before": None}
    if role in {"desk", "seat"} and before is None and enforcement.enabled(conn):
        result["pending"] = _unsaved(conn, ledger, identity, role, actor, records)
        import thread_remaining
        from thread_review_events import enabled, visible as reviewable
        if enabled(conn) and reviewable(conn, ledger, identity):
            sources = thread_remaining.gaps(conn, ledger, identity, actor, records)
            result["remaining_work_sources"] = list(sources.values())[:PAGE_SIZE]
    if role in {"desk", "seat"} and before is None and enforcement.cutoff(conn) is not None:
        seen = points.visible(conn, ledger, identity, actor, records)
        result["open_points"] = points.open_points(seen)
        result["filing_position"] = points.filing_position(conn, identity, records)
        result.update(review.status(conn, ledger, identity, role, seen, records))

    def frame_size():
        envelope = {"type": "thread_ledger.thread.status.ok", **result}
        if args.get("request_id") is not None:
            envelope["request_id"] = args["request_id"]
        return len(json.dumps(envelope).encode())

    def fit_references():
        for field in ("remaining_work_sources", "pending"):
            while result.get(field) and frame_size() > WS_MAX_SIZE:
                result[field].pop()

    # Never split a record or return a continuation that skips it.
    for item in candidates[:PAGE_SIZE]:
        result["events"].append(item)
        result["next_before"] = item["sequence"] if len(result["events"]) < len(candidates) else None
        fit_references()
        if frame_size() > WS_MAX_SIZE:
            result["events"].pop()
            if not result["events"]:
                raise ValueError("thread_status_frame_limit")
            result["next_before"] = result["events"][-1]["sequence"]
            break
    fit_references()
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
    combined = _combined_direct(conn, identity, role, sources)
    rows = {tuple(row[field] for field in SOURCE_FIELDS): row
            for row in _rows(conn, identity, actor, subjects=list(sources))}
    for subject, saved in sources.items():
        row = rows.get(subject)
        if not row or _display_source(_resolve_row(conn, ledger, identity, actor, row), combined) != saved:
            raise ValueError("thread_status_source_unavailable")
    if combined:
        _confirm_links(conn, ledger, identity, auth, records, rows)
    if result.get("remaining_work_sources"):
        import thread_remaining
        from thread_review_events import enabled, visible as reviewable
        if not enabled(conn) or not reviewable(conn, ledger, identity):
            result.pop("remaining_work_sources")
        else:
            current_gaps = thread_remaining.gaps(conn, ledger, identity, actor, _history(conn, identity)[0])
            result["remaining_work_sources"] = [source for source in result["remaining_work_sources"]
                                                if source in current_gaps.values()]
    if result.get("pending"):
        fresh = _unsaved(conn, ledger, identity, role, actor, _history(conn, identity)[0])
        result["pending"] = [item for item in result["pending"] if item in fresh]
    if result.get("open_points") or result.get("unplaced"):
        history = _history(conn, identity)[0]
        seen = points.visible(conn, ledger, identity, actor, history)
        for field, fresh in (("open_points", points.open_points(seen)),
                             ("unplaced", review.status(conn, ledger, identity, role, seen, history)["unplaced"])):
            result[field] = [item for item in result[field] if item in fresh]
    authorize_read(conn, ledger, identity, role, actor, generation, auth)
