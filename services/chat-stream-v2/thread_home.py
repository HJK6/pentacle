"""Durable ownership for the primary assistant's existing operator audience."""

import json
from contextlib import ExitStack
from hashlib import sha256
import sqlite3

from _shared.advisor_rule import OPERATOR_ORIGIN
import thread_tags as tags

CAPABILITY = "protected_home_v1"
SHARED_HISTORY_CAPABILITY = "shared_home_history_v1"
RESOLVE = "assistant.home.resolve"
CENSUS = "assistant.home.census"
HISTORY = "assistant.home.history"
READS = frozenset({RESOLVE, CENSUS, HISTORY})
PAUSED = "assistant_home_admission_paused"
AMBIGUOUS = "assistant_home_reconciliation_required"
VISIBLE_THREAD = "NOT EXISTS (SELECT 1 FROM v2_assistant_home_threads h WHERE h.thread_id=t.thread_id)"
_PROTECTED_TAG = """SELECT 1 FROM v2_assistant_home_threads h JOIN v2_thread_tags t ON t.target_id=h.thread_id
    WHERE t.target_kind='thread' AND t.subject_kind={kind} AND t.subject_stream={stream}
      AND t.subject_id={key}"""
_PROTECTED_OCCURRENCE = """SELECT 1 FROM v2_assistant_home_occurrences
    WHERE kind={kind} AND stream_id={stream} AND occurrence_id={key}"""
_PROTECTED_EVENT = """SELECT 1 FROM v2_thread_events x JOIN v2_assistant_home_threads h USING(thread_id)
    WHERE {kind}='thread_event' AND {stream}='' AND CAST(x.sequence AS TEXT)={key}"""


def _visible(kind, stream, key):
    return " AND ".join("NOT EXISTS (" + query.format(kind=kind, stream=stream, key=key) + ")"
                        for query in (_PROTECTED_TAG, _PROTECTED_OCCURRENCE, _PROTECTED_EVENT))


# A publication, aliased p, whose immutable destination proves home membership.
HOME_PUBLICATION = """(EXISTS (SELECT 1 FROM v2_assistant_home_threads h WHERE h.stream_id=p.stream_id
                       AND h.thread_id=json_extract(p.canonical_payload_json,'$.thread_id'))
            OR EXISTS (SELECT 1 FROM v2_assistant_home_occurrences m WHERE m.stream_id=p.stream_id
                       AND m.kind='publication' AND m.occurrence_id=p.publication_key))"""
VISIBLE_SUBJECT = _visible("e.subject_kind", "e.subject_stream", "e.subject_id")


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_home_discussions (
        stream_id TEXT NOT NULL, input_id TEXT NOT NULL, thread_id TEXT UNIQUE REFERENCES v2_threads(thread_id),
        desk TEXT, generation TEXT, send_key TEXT NOT NULL UNIQUE, receipt_id TEXT,
        selection_json TEXT, target TEXT, target_generation TEXT, birth TEXT, assignment_sequence INTEGER,
        claimed_at TEXT, stopped TEXT, failure TEXT,
        dispatch_id TEXT NOT NULL, mode TEXT NOT NULL, completed_at TEXT, withdrawal TEXT,
        UNIQUE(target,target_generation),
        PRIMARY KEY(stream_id, input_id))""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_home_discussion_dispatch
        ON v2_home_discussions(stream_id,dispatch_id)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_home_discussion_pending ON v2_home_discussions(stream_id)
        WHERE stopped IS NULL AND completed_at IS NULL""")
    # Unscoped registered devices share the original operator audience.
    # A private or scoped conversation can never enter this relation.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_assistant_home_threads (
        stream_id TEXT NOT NULL,
        thread_id TEXT PRIMARY KEY REFERENCES v2_threads(thread_id),
        canonical INTEGER NOT NULL CHECK(canonical IN (0,1)),
        used INTEGER NOT NULL DEFAULT 0 CHECK(used IN (0,1) AND used<=canonical)
    )""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_assistant_home_canonical
        ON v2_assistant_home_threads(stream_id) WHERE canonical=1""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_assistant_home_reviewed_opens (
        thread_id TEXT PRIMARY KEY REFERENCES v2_assistant_home_threads(thread_id) ON DELETE CASCADE,
        opening_sequence INTEGER NOT NULL REFERENCES v2_thread_events(sequence),
        census_revision TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_assistant_home_specialist_writes (
        kind TEXT NOT NULL CHECK(kind IN ('question','report')),
        item_id TEXT NOT NULL, publisher TEXT NOT NULL, generation TEXT NOT NULL,
        thread_id TEXT NOT NULL REFERENCES v2_assistant_home_threads(thread_id),
        binding_revision INTEGER NOT NULL,
        committed INTEGER NOT NULL DEFAULT 0 CHECK(committed IN (0,1)),
        PRIMARY KEY(kind,publisher,item_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_assistant_home_occurrences (
        kind TEXT NOT NULL CHECK(kind IN ('operator_message','publication')),
        stream_id TEXT NOT NULL, occurrence_id TEXT NOT NULL,
        source_thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        PRIMARY KEY(kind,stream_id,occurrence_id)
    )""")


def _binding(conn, stream):
    return conn.execute("""SELECT thread_id,used FROM v2_assistant_home_threads
        WHERE stream_id=? AND canonical=1""", (stream,)).fetchone()


def _owner(conn, stream):
    row = _binding(conn, stream)
    return row["thread_id"] if row else None


def protected(conn, thread_id):
    return isinstance(thread_id, str) and conn.execute(
        "SELECT 1 FROM v2_assistant_home_threads WHERE thread_id=?", (thread_id,)
    ).fetchone() is not None


def reviewed_open(conn, stream, identity, opening):
    """Verify an empty opening accepted by the existing operator in a reviewed census."""
    if opening["actor_generation"] is not None or not str(opening["actor"]).startswith("operator:"):
        return False
    return conn.execute("""SELECT 1 FROM v2_assistant_home_reviewed_opens o
        JOIN v2_assistant_home_threads h USING(thread_id)
        WHERE h.stream_id=? AND h.thread_id=? AND o.opening_sequence=?""",
                        (stream, identity, opening["sequence"])).fetchone() is not None


def register_detached_source(conn, ledger, stream, identity, ordinary_assignments):
    """Hide a detached source if its remaining work belongs entirely to the home."""
    if _owner(conn, stream) is None or ordinary_assignments or not conn.execute("""
        SELECT 1 FROM v2_assistant_home_occurrences WHERE stream_id=? AND source_thread_id=?""",
        (stream, identity)).fetchone():
        return
    from thread_leads import retained_lead

    if retained_lead(conn, identity) or conn.execute(f"""
        SELECT 1 FROM v2_thread_tags t WHERE target_kind='thread' AND target_id=?
        AND NOT EXISTS(SELECT 1 FROM v2_assistant_home_occurrences m WHERE m.source_thread_id=t.target_id
            AND m.kind=t.subject_kind AND m.stream_id=t.subject_stream AND m.occurrence_id=t.subject_id)
        UNION ALL SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? LIMIT 1""", (identity, "thread:" + identity)).fetchone():
        return
    # Undo already holds the specialist writer fences for the affected group.
    # Pending-work choices deliberately omit settled, unfiled records.
    if _specialist_inventory(conn, ledger, {identity}, set(), None):
        return
    conn.execute("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,0)",
                 (stream, identity))


def require_ordinary(conn, *thread_ids):
    if any(protected(conn, thread_id) for thread_id in thread_ids):
        raise ValueError("thread_not_found")


def require_ordinary_subject(conn, subject):
    if not conn.execute("SELECT " + _visible("?1", "?2", "?3"), subject).fetchone()[0]:
        raise ValueError("thread_subject_not_found")


def _mapped(conn, kind, stream, key):
    row = conn.execute("""SELECT source_thread_id FROM v2_assistant_home_occurrences
        WHERE kind=? AND stream_id=? AND occurrence_id=?""", (kind, stream, key)).fetchone()
    return row[0] if row else None


def input_owner(conn, stream, key, thread_id):
    if thread_id and (protected(conn, thread_id) or _mapped(conn, "operator_message", stream, key) == thread_id):
        return _owner(conn, stream)
    return None


def verified_home(conn, ledger, stream, auth):
    """Read the owner under the existing full, currently authenticated operator grant."""
    if not _is_primary(ledger, stream) or not auth.get("credential_id") or not auth.get("current_operator"):
        return None
    from thread_record import operator

    try:
        operator(ledger, auth)
    except ValueError:
        return None
    return _owner(conn, stream)


def source_belongs(conn, stream, source):
    return conn.execute("SELECT 1 FROM v2_assistant_home_threads WHERE stream_id=? AND thread_id=?",
                        (stream, source)).fetchone() is not None


def earlier_source(conn, stream, owner, source):
    return bool(source and source != owner and (
        source_belongs(conn, stream, source) or conn.execute("""SELECT 1 FROM v2_assistant_home_occurrences
            WHERE stream_id=? AND source_thread_id=? LIMIT 1""", (stream, source)).fetchone()))


def resolve_anchor(conn, stream, owner, source, message_id):
    if source is not None and not isinstance(source, str):
        raise ValueError("thread_not_found")
    if message_id is None:
        if source is not None and not source_belongs(conn, stream, source):
            raise ValueError("thread_not_found")
        if source is not None and source != owner:
            earlier = conn.execute(f"""SELECT input_identity FROM {tags.ROUTE_TABLE} WHERE stream_id=?
                AND json_extract(route_json,'$.home_thread_id')=? ORDER BY event_id DESC LIMIT 1""",
                                   (stream, source)).fetchone()
            if earlier:
                return resolve_anchor(conn, stream, owner, source, earlier["input_identity"])
        return {"thread_id": owner, "stream_id": stream, "source_thread_id": source}
    if not isinstance(message_id, str) or not message_id:
        raise ValueError("thread_not_found")
    if message_id.startswith("publication:"):
        key = message_id.removeprefix("publication:")
        row = conn.execute(f"""SELECT event_id,reply_to_message_id,canonical_payload_json FROM {tags.PUBLICATION_TABLE}
            WHERE stream_id=? AND publication_key=?""", (stream, key)).fetchone()
        origin = _publication_members(row)[0] if row else None
        verified = source_belongs(conn, stream, origin) or (
            origin and _mapped(conn, "publication", stream, key) == origin)
    else:
        origin = _input_source(conn, stream, message_id)
        verified = input_owner(conn, stream, message_id, origin) == owner
        row = conn.execute(f"SELECT event_id FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?",
                           (stream, message_id)).fetchone()
    if not verified or not row or source is not None and source != origin:
        raise ValueError("thread_not_found")
    return {"thread_id": owner, "stream_id": stream, "source_thread_id": origin,
            "message_id": message_id, "daemon_seq": row["event_id"]}


def _is_primary(ledger, stream):
    from assistant_composite import primary_assistant_name

    config = getattr(getattr(ledger, "composite", None), "config", None)
    return bool(config and config.name == primary_assistant_name()
                and config.direct_primary and ledger.composite_stream == stream)


# Home receipt proof only. Never confer registered-socket authority on a worker.
MANDATE_ORIGIN = "outbound_mandate_v1"


def mandate_origin(conn, stream, generation, actor, operation, request, identity):
    """Bind the send to the operator's committed upload in the USER transaction."""
    if not operation or not generation or not conn.execute("""
        SELECT 1 FROM voice_operations
        WHERE principal=? AND operation_id=? AND origin_stream_id=? AND origin_generation=?
          AND json_extract(data, '$.state')='submitting'
          AND json_extract(data, '$.attempt.request_id')=?
          AND json_extract(data, '$.server_mandate.request_id')=?
          AND json_extract(data, '$.server_mandate.msg_id')=?
        """, (actor, operation, stream, generation, request, request, identity)).fetchone():
        raise ValueError("thread_writer_upgrade_required")
    return MANDATE_ORIGIN


def _input_proof(conn, stream, input_id, *, history=False):
    sql = f"""SELECT json_extract(r.route_json,'$.home_thread_id') AS thread_id,s.receipt_id
        FROM {tags.ROUTE_TABLE} r JOIN {tags.RECEIPT_TABLE} s
          ON s.to_stream_id=r.stream_id AND s.request_id=r.input_request_id
        WHERE r.stream_id=? AND r.input_identity=? AND r.operator_origin IN (?,?)
          AND r.actor_stream_id GLOB 'operator:*'
          AND json_extract(r.route_json,'$.admission_mode')='direct_primary'
          AND NOT coalesce(json_extract(r.route_json,'$.desk_dispatch'),0)
          AND s.optimistic_id=r.input_identity AND s.actor_stream_id=r.actor_stream_id
          AND s.actor_trusted=1 AND s.state='landed' AND s.submission_confirmed=1
        """
    args = (stream, input_id, OPERATOR_ORIGIN, MANDATE_ORIGIN)
    if history:
        rows = tags.history_query(conn, sql, args, receipt_stream=stream).fetchall()
        return rows[0] if len(rows) == 1 else None
    return conn.execute(sql, args).fetchone()


def _input_source(conn, stream, input_id):
    row = _input_proof(conn, stream, input_id)
    return row["thread_id"] if row else None


def original_receipt(conn, stream, input_id):
    row = _input_proof(conn, stream, input_id)
    return row["receipt_id"] if row else None


def pending_answer(conn, ledger, stream, input_id, question):
    """Recover only the original accepted operator message reserved for this card."""
    if not _is_primary(ledger, stream) or tags.setting(conn, tags.PROTECTED_HOME) == "off":
        return None
    origin = question.get("origin_thread_id")
    home = _owner(conn, stream)
    if not home or not source_belongs(conn, stream, origin) or _input_source(conn, stream, input_id) != home:
        return None
    row = conn.execute(f"""SELECT body FROM {tags.ROUTE_TABLE}
        WHERE stream_id=? AND input_identity=? AND reply_to_question_id=?
        AND routing_state='queued' AND json_extract(route_json,'$.home_question_answer_pending')=1
        AND json_extract(route_json,'$.home_report_submit') IS NULL""",
                       (stream, input_id, question["question_id"])).fetchone()
    return row["body"] if row else None


def handler(conn, ledger, stream, thread_id):
    """Resolve the current desk for existing home work, including during an admission pause."""
    if not _is_primary(ledger, stream) or thread_id != _owner(conn, stream) or thread_id is None:
        return None
    from store_routing import _assistant_actor_conn

    binding = ledger.composite.owed.binding(conn)
    seat, generation = binding["stream_id"], binding["generation"]
    try:
        _assistant_actor_conn(conn, seat, generation)
    except ValueError:
        return None
    return {"stream_id": seat, "generation": generation}


def publication_home(conn, stream, thread_id, *, reply_to_ids=()):
    """Resolve a checked desk publication's frozen physical destination to its owner."""
    owner = _owner(conn, stream)
    if not owner or not thread_id:
        return None
    if reply_to_ids:
        if any(_input_source(conn, stream, key) != thread_id or input_owner(conn, stream, key, thread_id) != owner
               for key in reply_to_ids):
            return None
    elif thread_id != owner:
        return None
    return owner


def record_publication(conn, stream, key, thread_id):
    """An authenticated late reply to a mapped request keeps its original destination."""
    if not protected(conn, thread_id):
        conn.execute("""INSERT INTO v2_assistant_home_occurrences(kind,stream_id,occurrence_id,source_thread_id)
            VALUES ('publication',?,?,?)""", (stream, key, thread_id))
    mark_used(conn, stream)


def history_publications(conn, stream, message_ids):
    """Mark only publications whose immutable destinations prove home membership."""
    keys = [key.removeprefix("publication:") for key in message_ids if key.startswith("publication:")]
    if not keys:
        return {}
    # The join order is fixed: by stream first, SQLite reads every publication for each lookup.
    return dict(conn.execute(f"""SELECT 'publication:' || p.publication_key,p.event_id
        FROM (SELECT DISTINCT value FROM json_each(?2)) k CROSS JOIN {tags.PUBLICATION_TABLE} p
        WHERE p.stream_id=?1 AND p.publication_key=k.value
          AND p.merged_into_event_id IS NULL AND {HOME_PUBLICATION}""",
                             (stream, json.dumps(keys))))


def mark_used(conn, stream):
    conn.execute("UPDATE v2_assistant_home_threads SET used=1 WHERE stream_id=? AND canonical=1", (stream,))


def _publication_members(row):
    payload = json.loads(row["canonical_payload_json"])
    members = payload.get("reply_to_message_ids") or (
        [row["reply_to_message_id"]] if row["reply_to_message_id"] else [])
    return payload.get("thread_id"), members


def _ordinary_occurrence(conn, kind, origin, key):
    if kind == "report":
        from thread_source_events import report_source

        report = report_source(conn, key)
        return report is not None and report["from_stream_id"] == origin
    if not origin.startswith("thread:") or kind not in {"operator_message", "publication"}:
        return False
    column, table = (
        ("input_identity", tags.ROUTE_TABLE) if kind == "operator_message"
        else ("publication_key", tags.PUBLICATION_TABLE)
    )
    return conn.execute(f"SELECT 1 FROM {table} WHERE stream_id=? AND {column}=?", (origin, key)).fetchone() is not None


def _versioned_plan(plan):
    return plan | {"revision": sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()}


def _specialist_reservation_state(reservation, questions, reports):
    if reservation["committed"]:
        return "committed"
    if reservation["kind"] == "question":
        if questions is None:
            return "unresolved"
        source = questions.execute("""SELECT origin_thread_id,producer_stream_id,producer_session_generation
            FROM agent_questions WHERE question_id=?""", (reservation["item_id"],)).fetchone()
    else:
        if reports is None:
            return "unresolved"
        source = reports.execute("""SELECT origin_thread_id,stream_id,author_generation
            FROM assets WHERE stream_id=? AND asset_id=?""",
                                 (reservation["publisher"], reservation["item_id"])).fetchone()
    if source is None:
        return "absent"
    expected = reservation["thread_id"], reservation["publisher"], reservation["generation"]
    return "committed" if tuple(source) == expected else "unresolved"


def _settle_specialist_reservations(conn, stream, inventory):
    pending = [row for row in inventory if row[0] == "reservation" and not row[-2]]
    if any(row[-1] == "unresolved" for row in pending):
        return False
    for _, item_id, source, kind, publisher, generation, _, _, state in pending:
        match = "WHERE kind=? AND item_id=? AND publisher=? AND generation=? AND thread_id=? AND committed=0"
        args = (kind, item_id, publisher, generation, source)
        if state == "committed":
            conn.execute("UPDATE v2_assistant_home_specialist_writes SET committed=1 " + match, args)
            mark_used(conn, stream)
        else:
            conn.execute("DELETE FROM v2_assistant_home_specialist_writes " + match, args)
    return True


def _report_review_revision(db, host, session, asset):
    key = host, session, asset
    review = db.execute("""SELECT revision,accepts,asked FROM report_reviews
        WHERE host=? AND session_name=? AND asset_id=?""", key).fetchone()
    comments = [tuple(row) for row in db.execute("""SELECT comment_id,parent_comment_id,updated_at,resolved,resolved_at,sent_revision
        FROM asset_comments WHERE host=? AND session_name=? AND asset_id=? ORDER BY comment_id""", key)]
    return sha256(json.dumps((tuple(review) if review else None, comments)).encode()).hexdigest()


def _specialist_inventory(conn, ledger, sources, aliases, external):
    """Version the authoritative rows even when the filing worker has not tagged them."""
    import thread_work

    if not sources:
        return []
    notify = getattr(ledger.server, "notify", None)
    reports_path = getattr(getattr(notify, "report_assets", None), "_db_path", None)
    configured = conn.execute("SELECT 1 FROM kv WHERE k=?", (tags.ASSET_WRITES,)).fetchone()
    if configured and (not ledger.questions_path or not reports_path):
        raise ValueError(AMBIGUOUS)
    source_ids = json.dumps(sorted(sources))
    question_assignments = thread_work.assignments(conn, sorted(sources), "question")
    report_assignments = thread_work.assignments(conn, sorted(sources), "report")
    assigned_origins = {origin for origin, _ in question_assignments.keys() | report_assignments.keys()}
    identities = json.dumps(sorted(sources | assigned_origins))
    tagged_questions = {}
    for row in conn.execute("""SELECT subject_id,target_id FROM v2_thread_tags
            WHERE subject_kind IN ('question','answer') AND subject_stream='' AND target_kind='thread'
            AND target_id IN (SELECT value FROM json_each(?)) ORDER BY subject_id,target_id""", (source_ids,)):
        tagged_questions.setdefault(row[0], set()).add(row[1])
    reservations = conn.execute("""SELECT * FROM v2_assistant_home_specialist_writes
        WHERE thread_id IN (SELECT value FROM json_each(?)) ORDER BY kind,publisher,item_id""", (identities,)).fetchall()
    items = []
    verified_questions = set()
    verified_reports = set()
    report_revisions = {}
    writing = external is not None
    try:
        with ExitStack() as readers:
            stack = external if writing else readers
            questions = thread_work._external(stack, ledger.questions_path, writing)
            if questions:
                columns = {row["name"] for row in questions.execute("PRAGMA table_info(agent_questions)")}
                if not columns or configured and "origin_thread_id" not in columns:
                    raise ValueError(AMBIGUOUS)
                if "origin_thread_id" in columns:
                    for row in questions.execute("""SELECT question_id,origin_thread_id,producer_stream_id,
                            producer_session_generation,state,updated_at,answered_at,snoozed_until
                        FROM agent_questions WHERE origin_thread_id IN (SELECT value FROM json_each(?))
                        OR question_id IN (SELECT value FROM json_each(?)) ORDER BY question_id""",
                                                 (identities, json.dumps(sorted(tagged_questions)))):
                        identity, origin = row[:2]
                        if not origin:
                            for target in sorted(tagged_questions[identity]):
                                if target in aliases:
                                    raise ValueError(AMBIGUOUS)
                                items.append(("question", identity, target, target, 0, "ordinary", *row[2:]))
                            continue
                        assigned, version = thread_work.owner(conn, origin, "question:" + identity)
                        verified_questions.add((origin, "question:" + identity))
                        if origin not in sources and assigned not in sources and identity not in tagged_questions:
                            continue
                        if origin in aliases and assigned != origin:
                            raise ValueError(AMBIGUOUS)
                        items.append(("question", identity, origin, assigned, version,
                                      "home" if origin in aliases else "ordinary", *row[2:]))
            reports = thread_work._external(stack, reports_path, writing)
            if reports:
                for row in reports.execute("""SELECT stream_id,asset_id,revision,origin_thread_id,
                            author_generation,review_status,updated_at,host,session_name
                        FROM assets WHERE origin_thread_id IN (SELECT value FROM json_each(?))
                        ORDER BY stream_id,asset_id,revision""", (identities,)):
                    publisher, asset, revision, origin = row[:4]
                    identity = thread_work.report_work_id(publisher, asset, revision)
                    verified_reports.add((origin, identity))
                    report_revisions[origin, publisher, asset] = revision
                    assigned, version = thread_work.owner(conn, origin, identity)
                    if origin not in sources and assigned not in sources:
                        continue
                    if origin in aliases and assigned != origin:
                        raise ValueError(AMBIGUOUS)
                    review_revision = _report_review_revision(reports, row["host"], row["session_name"], asset)
                    items.append(("asset", identity, origin, assigned, version,
                                  "home" if origin in aliases else "ordinary", *row[4:7], review_revision))
                for row in reports.execute("""SELECT submit_id,delivery,stream_id,asset_id,revision,
                            json_extract(receipt,'$.origin_thread_id') AS origin
                        FROM report_submits WHERE origin IN (SELECT value FROM json_each(?)) ORDER BY submit_id""",
                                           (identities,)):
                    verified_reports.add((row["origin"], thread_work.report_work_id(row["stream_id"], row["asset_id"], row["revision"])))
                    items.append(("report_submit", row["submit_id"], row["origin"], row["delivery"]))
            items.extend(("reservation", row["item_id"], row["thread_id"], row["kind"], row["publisher"],
                          row["generation"], row["binding_revision"], row["committed"],
                          _specialist_reservation_state(row, questions, reports)) for row in reservations)
    except (OSError, sqlite3.Error) as exc:
        raise ValueError(AMBIGUOUS) from exc
    if question_assignments.keys() - verified_questions:
        raise ValueError(AMBIGUOUS)
    for origin, key in sorted(report_assignments.keys() - verified_reports):
        try:
            publisher, asset, revision = json.loads(key.removeprefix("report:"))
            if type(revision) is not int or report_revisions.get((origin, publisher, asset), 0) <= revision:
                raise ValueError(AMBIGUOUS)
        except (TypeError, ValueError) as exc:
            raise ValueError(AMBIGUOUS) from exc
        items.append(("report_assignment", key, origin, report_assignments[origin, key], "superseded"))
    return items


def _pending_envelopes(conn, stream, inputs):
    from store_routing import _open_direct_dispatches_conn

    envelopes = []
    for pending in _open_direct_dispatches_conn(conn, stream):
        key = pending["input_identity"]
        row = conn.execute(f"SELECT route_json,delivery_state FROM {tags.ROUTE_TABLE} WHERE route_id=?",
                           (pending["route_id"],)).fetchone()
        envelope = json.loads(row["route_json"]).get("direct_envelope")
        if not isinstance(envelope, dict):
            if key in inputs:
                raise ValueError(AMBIGUOUS)
            continue
        members = envelope.get("batch_reply_to_message_ids", [key])
        if not isinstance(members, list) or not all(isinstance(member, str) for member in members):
            raise ValueError(AMBIGUOUS)
        if key not in inputs and not any(member in inputs for member in members):
            continue
        if key not in inputs or key not in members or any(inputs.get(member) != inputs[key] for member in members):
            raise ValueError(AMBIGUOUS)
        envelopes.append((pending["dispatch_id"], inputs[key], members, row["delivery_state"]))
    return envelopes


def census(conn, ledger, *, external=None):
    """Inventory only safe ownership dispositions and bind them to source revisions."""
    import thread_composite
    import thread_leads
    import thread_registry as registry

    stream = ledger.composite_stream
    owner = _owner(conn, stream)
    aliases = [row[0] for row in conn.execute("""SELECT thread_id FROM v2_assistant_home_threads
        WHERE stream_id=? ORDER BY thread_id""", (stream,))]
    occurrences = [tuple(row) for row in conn.execute("""SELECT kind,occurrence_id,source_thread_id
        FROM v2_assistant_home_occurrences WHERE stream_id=? ORDER BY kind,occurrence_id""", (stream,))]
    inputs, publications, ordinary_publications, dispatches, revisions = {}, {}, {}, {}, {}
    files = []
    for row in conn.execute(f"""SELECT input_identity,dispatch_id,json_extract(route_json,'$.home_thread_id'),attachments_json
        FROM {tags.ROUTE_TABLE} WHERE stream_id=?
         AND json_extract(route_json,'$.home_thread_id') IS NOT NULL ORDER BY input_identity""", (stream,)):
        key, dispatch, thread_id, attachments = tuple(row)
        if _input_source(conn, stream, key) != thread_id:
            raise ValueError(AMBIGUOUS)
        inputs[key] = thread_id
        if attachments and attachments != "[]":
            files.append(("operator_message", key, thread_id, sha256(attachments.encode()).hexdigest()))
        if dispatch:
            dispatches[dispatch] = thread_id
    sources = set(inputs.values()) | set(aliases) | {source for _, _, source in occurrences}
    if sources:
        for row in conn.execute(f"""SELECT publication_key,dispatch_id,reply_to_message_id,canonical_payload_json
            FROM {tags.PUBLICATION_TABLE} WHERE stream_id=? ORDER BY publication_key""", (stream,)):
            target, members = _publication_members(row)
            if target not in sources and row["dispatch_id"] not in dispatches and not any(key in inputs for key in members):
                if target:
                    ordinary_publications[row["publication_key"]] = target
                continue
            if target not in sources or any(inputs.get(key) != target for key in members):
                raise ValueError(AMBIGUOUS)
            publications[row["publication_key"]] = target
            attachments = json.loads(row["canonical_payload_json"]).get("attachments")
            if attachments:
                files.append(("publication", row["publication_key"], target,
                              sha256(json.dumps(attachments, sort_keys=True).encode()).hexdigest()))
    groups = {source: registry.thread_source_ids(conn, source) for source in sorted(sources)}
    specialist = _specialist_inventory(conn, ledger, {item for group in groups.values() for item in group},
                                       set(aliases), external)
    pending = _pending_envelopes(conn, stream, inputs)
    facts = {"specialist_records": specialist, "pending_envelopes": pending, "file_references": files}
    if owner:
        revisions = {source: registry.revision(conn, source, ledger.questions_path) for source in groups}
        for kind, key, origin in occurrences:
            if (inputs if kind == "operator_message" else publications).get(key) != origin:
                raise ValueError(AMBIGUOUS)
        return _versioned_plan({"eligible": [owner], "aliases": aliases, "mixed": occurrences,
                                "source_revisions": revisions, **facts})
    ordinary_questions = {item[1] for item in specialist if item[0] == "question"}
    ordinary_sources = {item[2] for item in specialist} | {
        item[3] for item in specialist if item[0] in {"question", "asset", "report_assignment"}}
    live, pure, mixed = [], [], []
    for thread_id in sorted(sources):
        row = conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, thread_id)).fetchone()
        if not row:
            raise ValueError(AMBIGUOUS)
        try:
            relatives = thread_composite._sources(conn, ledger, thread_id, allow_home=True)
        except ValueError as exc:
            raise ValueError(AMBIGUOUS) from exc
        relatives_json = json.dumps(relatives)
        ordinary = (relatives != [thread_id] or bool(thread_leads.retained_lead(conn, thread_id))
                    or bool(set(relatives) & ordinary_sources))
        for item in conn.execute("""SELECT DISTINCT subject_kind,subject_stream,subject_id FROM v2_thread_tags
            WHERE target_kind='thread' AND target_id IN (SELECT value FROM json_each(?))""", (relatives_json,)):
            kind, origin, key = tuple(item)
            if origin == stream and (kind == "operator_message" and inputs.get(key) in relatives
                                     or kind == "publication" and publications.get(key) in relatives):
                continue
            verified_ordinary_post = origin == stream and kind == "publication" and ordinary_publications.get(key) in relatives
            verified_question = kind in {"question", "answer"} and origin == "" and key in ordinary_questions
            if not verified_ordinary_post and not verified_question and not _ordinary_occurrence(conn, kind, origin, key):
                raise ValueError(AMBIGUOUS)
            ordinary = True
        if conn.execute(f"SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? LIMIT 1",
                        ("thread:" + thread_id,)).fetchone():
            ordinary = True
        revisions[thread_id] = registry.revision(conn, thread_id, ledger.questions_path)
        if ordinary:
            mixed.append(thread_id)
            continue
        pure.append(thread_id)
        if row["state"] == "open":
            live.append(thread_id)
    occurrences = [(kind, key, origin) for kind, items in (("operator_message", inputs), ("publication", publications))
                   for key, origin in sorted(items.items()) if origin in mixed]
    return _versioned_plan({"eligible": live, "aliases": pure, "mixed": occurrences,
                            "source_revisions": revisions, **facts})


def configure(conn, ledger, value, args, actor, external):
    """Called in the setting writer, so census and protection commit together."""
    stream = ledger.composite_stream
    if not _is_primary(ledger, stream):
        raise ValueError("assistant_home_unavailable")
    prior = _binding(conn, stream)
    if value == "on" and prior and tags.setting(conn, tags.PROTECTED_HOME) == "paused":
        plan = census(conn, ledger, external=external)
        if (args.get("home_revision") != plan["revision"]
                or not _settle_specialist_reservations(conn, stream, plan["specialist_records"])):
            raise ValueError(AMBIGUOUS)
    if value == "off" and prior:
        owner = prior["thread_id"]
        if conn.execute("""SELECT 1 FROM v2_assistant_home_specialist_writes
            WHERE thread_id=? AND committed=0 LIMIT 1""", (owner,)).fetchone():
            try:
                inventory = _specialist_inventory(conn, ledger, {owner}, {owner}, external)
            except ValueError:
                return "paused"
            if not _settle_specialist_reservations(conn, stream, inventory):
                return "paused"
            prior = _binding(conn, stream)
        if prior["used"]:
            return "paused"
        reviewed = conn.execute("""SELECT opening_sequence FROM v2_assistant_home_reviewed_opens
            WHERE thread_id=?""", (owner,)).fetchone()
        if reviewed:
            opening = reviewed["opening_sequence"]
            events = conn.execute("SELECT sequence,operation FROM v2_thread_events WHERE thread_id=?",
                                  (owner,)).fetchall()
            ordinary = conn.execute("""SELECT 1 FROM v2_thread_tags
                WHERE (target_kind='thread' AND target_id=?)
                   OR (subject_kind='thread_event' AND subject_stream='' AND subject_id=?)
                UNION ALL SELECT 1 FROM v2_thread_work_tags WHERE origin=? OR thread_id=? LIMIT 1""",
                                    (owner, str(opening), owner, owner)).fetchone()
            if [tuple(row) for row in events] != [(opening, "opened")] or ordinary:
                return "paused"
            conn.execute("DELETE FROM v2_assistant_home_reviewed_opens WHERE thread_id=?", (owner,))
        conn.execute("DELETE FROM v2_assistant_home_threads WHERE stream_id=?", (stream,))
        conn.execute("DELETE FROM v2_assistant_home_occurrences WHERE stream_id=?", (stream,))
        if reviewed:
            conn.execute("""DELETE FROM v2_thread_entries
                WHERE subject_kind='thread_event' AND subject_stream='' AND subject_id=?""", (str(opening),))
            conn.execute("DELETE FROM v2_thread_events WHERE thread_id=? AND sequence=?", (owner, opening))
            conn.execute("DELETE FROM v2_threads WHERE thread_id=? AND stream_id=?", (owner, stream))
    if value == "on" and not prior:
        if tags.setting(conn, tags.LEGACY_CUTOFF) != "on":
            raise ValueError("assistant_home_writer_unavailable")
        plan = census(conn, ledger, external=external)
        live = plan["eligible"]
        owner = live[0] if len(live) == 1 else None
        reviewed_opening = False
        approval = args.get("home_revision")
        if approval is not None and approval != plan["revision"]:
            raise ValueError(AMBIGUOUS)
        reviewed = bool(plan["mixed"] or plan["aliases"] and len(live) != 1)
        if reviewed:
            if approval != plan["revision"]:
                raise ValueError(AMBIGUOUS)
            if len(live) > 1:
                owner = args.get("home_thread_id")
                if owner not in live:
                    raise ValueError(AMBIGUOUS)
            elif not live:
                import thread_registry as registry

                if args.get("home_thread_id") != "new":
                    raise ValueError(AMBIGUOUS)
                owner = registry.request(conn, stream, "thread.open", {"title": ledger.composite.config.title},
                                         actor, None)["thread_id"]
                reviewed_opening = True
        sources = set(plan["aliases"])
        if owner:
            sources.add(owner)
        conn.executemany("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,?)",
                         ((stream, source, int(source == owner)) for source in sorted(sources)))
        if reviewed_opening:
            conn.execute("""INSERT INTO v2_assistant_home_reviewed_opens(thread_id,opening_sequence,census_revision)
                SELECT thread_id,sequence,? FROM v2_thread_events WHERE thread_id=? AND operation='opened'""",
                         (approval, owner))
        conn.executemany("""INSERT INTO v2_assistant_home_occurrences(kind,stream_id,occurrence_id,source_thread_id)
            VALUES (?,?,?,?)""", ((kind, stream, key, source) for kind, key, source in plan["mixed"]))
    return value


def admit(conn, ledger, stream, actor, key):
    """Bind the first request in the same writer as its event and receipt."""
    import thread_registry as registry

    if not _is_primary(ledger, stream):
        raise ValueError("assistant_home_unavailable")
    if tags.setting(conn, tags.PROTECTED_HOME) != "on":
        raise ValueError(PAUSED)
    owner = _owner(conn, stream)
    if owner is None:
        if conn.execute("SELECT 1 FROM v2_threads WHERE stream_id=? AND request_id=?", (stream, key)).fetchone():
            raise ValueError("thread_request_conflict")
        owner = registry.request(conn, stream, "thread.open", {"title": ledger.composite.config.title, "request_id": key},
                                 actor, None)["thread_id"]
        conn.execute("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,1)",
                     (stream, owner))
    mark_used(conn, stream)
    return owner
