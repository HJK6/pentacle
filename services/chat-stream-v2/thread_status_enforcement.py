"""Per-thread coverage facts for verified inputs, independently of status history."""

import json
import logging
import sqlite3

from retention import RetentionError

import thread_direct
import thread_home
import thread_leads
import thread_organization as organization
import thread_registry as registry
import thread_tags as tags

log = logging.getLogger(__name__)

LABELS = frozenset({"decision", "objective", "query"})
ACTIVATION = "thread.status.enforcement.activation"
# Earlier daemons overwrite ACTIVATION at each enable and never touch this one.
START = "thread.status.enforcement.start"
TABLE = "v2_thread_status_coverage"
INPUT_KINDS = ("operator_message", "direct_message")
COVERAGE_KINDS = (*INPUT_KINDS, "answer", "report")
SOURCE_ERRORS = (RetentionError, ValueError, sqlite3.Error, OSError, KeyError, TypeError)
UNAVAILABLE = "thread_ledger_source_unavailable"


def initialize(conn):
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
    if not any(row["name"] == "missed_at" for row in conn.execute(f"PRAGMA table_info({TABLE})")):
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN missed_at TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_status_setting_audit (
        audit_id INTEGER PRIMARY KEY, actor TEXT NOT NULL, actor_generation TEXT,
        old_value TEXT NOT NULL, new_value TEXT NOT NULL, ruling_message_id TEXT UNIQUE,
        reason TEXT NOT NULL, created_at TEXT NOT NULL)""")
    if not any(row["name"] == "setting" for row in conn.execute("PRAGMA table_info(v2_thread_status_setting_audit)")):
        conn.execute(f"""ALTER TABLE v2_thread_status_setting_audit
            ADD COLUMN setting TEXT NOT NULL DEFAULT '{tags.STATUS_ENFORCEMENT}'""")
    _pin(conn)


def record_setting(conn, name, actor, generation, value, reference=None, reason="Direct operator setting"):
    conn.execute("""INSERT INTO v2_thread_status_setting_audit
        (setting,actor,actor_generation,old_value,new_value,ruling_message_id,reason,created_at)
        VALUES (?,?,?,?,?,?,?,?)""", (name, actor, generation, tags.setting(conn, name),
                                      value, reference, reason, tags.timestamp()))


def authorize_desk_setting(conn, ledger, args, actor, generation):
    """Record a new ruling, or recognize its exact current retry without mutation."""
    reference, reason = args.get("ruling_message_id"), args.get("reason")
    name = args["name"]
    if (reference is None and name in (tags.CLOSE_CHECK, tags.CLOSE_NOTICE, tags.HOME_DISCUSSIONS)
            and args.get("value") == "off" and isinstance(reason, str) and reason.strip()):
        if tags.setting(conn, name) == "off":
            return False
        record_setting(conn, name, actor, generation, "off", reason=reason.strip())
        return True
    if not isinstance(reference, str) or not reference.strip() or not isinstance(reason, str) or not reason.strip():
        raise ValueError("thread_ledger_unauthorized")
    try:
        if name == tags.HOME_DISCUSSIONS and reference.startswith("answer:"):
            import home_discussion
            approved = (args.get("value") == "enforce"
                        and home_discussion.approved_setting(conn, ledger, reference.removeprefix("answer:")))
        else:
            approved = organization._operator_reference(conn, ledger, reference, actor, registered=True)
    except (AttributeError, *SOURCE_ERRORS):
        approved = False
    if not approved:
        raise ValueError("thread_ledger_unauthorized")
    value = tags.setting_value(name, args.get("value"))
    reason = reason.strip()
    prior = conn.execute("""SELECT * FROM v2_thread_status_setting_audit WHERE ruling_message_id=?""",
                         (reference,)).fetchone()
    if prior:
        latest = conn.execute("SELECT max(audit_id) FROM v2_thread_status_setting_audit WHERE setting=?",
                              (name,)).fetchone()[0]
        if (prior["audit_id"] != latest or (prior["actor"], prior["actor_generation"], prior["new_value"], prior["reason"])
                != (actor, generation, value, reason) or tags.setting(conn, name) != value):
            raise ValueError("thread_status_setting_conflict")
        return False
    record_setting(conn, name, actor, generation, value, reference, reason)
    return True


def enabled(conn):
    return tags.setting(conn, tags.STATUS_ENFORCEMENT) == "on"


def activate(conn):
    from thread_status import _frontier

    frontier = _frontier(conn)
    if frontier is None:
        raise ValueError("thread_status_enforcement_source_unavailable")
    # The first activation fixes the start. Switching off and on again does not move it.
    conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO NOTHING",
                 (ACTIVATION, json.dumps({"saved_at": tags.timestamp(), "frontier": frontier}, sort_keys=True)))
    _pin(conn)


def _pin(conn):
    conn.execute("INSERT INTO kv(k,v) SELECT ?,v FROM kv WHERE k=? ON CONFLICT(k) DO NOTHING", (START, ACTIVATION))


def activation(conn):
    return cutoff(conn) if enabled(conn) else None


def cutoff(conn):
    """Where counting started, also while it is switched off."""
    row = conn.execute("SELECT v FROM kv WHERE k=?", (START,)).fetchone()
    return json.loads(row[0]) if row else None


def require_desk(conn, ledger, inputs, actor, generation):
    if any(isinstance(value, dict) and "status_by_thread" in value for value in inputs.values()):
        desk = ledger.composite.owed.binding(conn)
        if (desk.get("stream_id"), desk.get("generation")) != (actor, generation):
            raise ValueError("assistant_classify_provenance_unverified")


def scoped(conn, ledger, identity, states):
    if (not enabled(conn) or tags.setting(conn, tags.APPEND_V2) != "on"
            or tags.setting(conn, tags.EVOLUTION) != "off"):
        return False
    registry.require_enabled(conn)
    thread_home.require_ordinary(conn, identity)
    if thread_direct.audience(conn, identity) is not None:
        return False
    current = registry._show(conn, ledger.composite_stream, identity)
    # A survivor counts its own inputs. The threads merged into it were settled first.
    return (current["state"] in states and current["canonical_thread_id"] == identity
            and current["merged_into"] is None
            and organization._home_filing_sources(conn, ledger, identity)[0] == identity)


def ordinary_scope(conn, ledger, identity, *, states=("open",)):
    try:
        return scoped(conn, ledger, identity, states)
    except SOURCE_ERRORS:
        return False


def _after_start(conn, row, start):
    """Whether an operator input was admitted after the pinned start. This never changes for a message."""
    from thread_status import _input_position

    if row["author"] != "operator":
        return False
    position = _input_position(conn, row)
    if position is not None and position[0] == "receipts":
        from store import _send_is_alias

        receipts = tags.receipt_rows(conn, row["subject_id"], row["subject_stream"]).fetchall()
        landed = next((receipt for receipt in receipts if receipt["receipt_rowid"] == position[1]), None)
        if not landed or not tags.direct_receipt(landed) or not landed["receipt_id"] or _send_is_alias(landed):
            return False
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
            return False
    return position is not None and position[1] > start["frontier"][position[0]]


def counted(conn, subjects):
    """The operator messages among these that count, also when a reader may no longer see them."""
    from thread_ledger import _entry_out
    from thread_status import SOURCE_FIELDS

    start = cutoff(conn)
    subjects = [subject for subject in subjects if subject[0] in INPUT_KINDS]
    if start is None or not subjects:
        return frozenset()
    try:
        rows = map(_entry_out, conn.execute("""SELECT e.* FROM json_each(?) ids CROSS JOIN v2_thread_entries e
            ON e.subject_kind=json_extract(ids.value,'$[0]') AND e.subject_stream=json_extract(ids.value,'$[1]')
            AND e.subject_id=json_extract(ids.value,'$[2]')""", (json.dumps(subjects),)))
        return frozenset(tuple(row[field] for field in SOURCE_FIELDS) for row in rows if _after_start(conn, row, start))
    except SOURCE_ERRORS as exc:
        raise ValueError(UNAVAILABLE) from exc


def require_records(conn, thread_id, actor, rows):
    """Refuse to judge a thread while a current operator message that may count has lost its delivery record.

    A retired message is not current. Tells are left out, because retention deletes delivered ones."""
    from thread_ledger import _entry_out
    from thread_milestones import _visible
    from thread_status import _operator_route

    start = cutoff(conn)
    if start is None:
        return
    # The thread's own chat names its messages through the same record, so look at what was filed.
    own = map(_entry_out, conn.execute("""SELECT * FROM v2_thread_entries
        WHERE subject_kind='operator_message' AND subject_stream=?""", ("thread:" + thread_id,)))
    since = tags.instant(start["saved_at"]).replace(microsecond=0)
    for row in (*rows, *own):
        if row["author"] != "operator" or tags.instant(row["happened_at"]) < since:
            continue
        if row["subject_kind"] == "operator_message":
            recorded = _operator_route(conn, row)
        elif "receipt_rowid" in row["pointer"]:
            recorded = any(receipt["receipt_rowid"] == row["pointer"]["receipt_rowid"]
                           for receipt in tags.receipt_rows(conn, row["subject_id"], row["subject_stream"]))
        else:
            continue
        if not recorded and _visible(conn, row, actor):
            raise ValueError(UNAVAILABLE)


def _eligible(conn, ledger, thread_id, actor, row, start, *, strict=False):
    from thread_status import _resolve_row

    if row["subject_kind"] in INPUT_KINDS:
        try:
            return _resolve_row(conn, ledger, actor, row, strict=strict) if _after_start(conn, row, start) else None
        except SOURCE_ERRORS as exc:
            if strict:
                raise ValueError(UNAVAILABLE) from exc
            return None
    if tags.instant(row["happened_at"]) <= tags.instant(start["saved_at"]):
        return None
    source = _resolve_row(conn, ledger, actor, row, strict=strict)
    if source is None:
        return None
    if row["subject_kind"] == "answer":
        from thread_milestones import _question_page, _review
        question = _question_page(ledger, [row]).get(row["subject_id"])
        try:
            result = _review(conn, ledger, row, question, thread_id)
            if result and result["kind"] == "design_result" and result["outcome"] == "approved":
                return source
        except SOURCE_ERRORS as exc:
            if strict:
                raise ValueError(UNAVAILABLE) from exc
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
    from thread_status import _rows

    start = activation(conn)
    if start is None:
        return None
    rows = _rows(conn, thread_id, actor, subjects=[subject], own=True)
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
    from thread_status import SOURCE_FIELDS

    labels = {}
    for record in records:
        source = record["source"]
        kind = record["kind"]
        if source is not None and kind in {"objective", "check", "decision"}:
            subject = tuple(source[field] for field in SOURCE_FIELDS)
            labels.setdefault(subject, set()).add("objective" if kind == "check" else kind)
    return labels


def record_lead(conn, ledger, identity, actor, generation, marks, accepted, history):
    from thread_status import SOURCE_FIELDS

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


def pending(conn, ledger, identity, actor, history, *, subjects=None, unclaimed=False, available=None,
            states=("open",), limit=10, strict=False):
    from thread_status import SOURCE_FIELDS, _rows

    if not (scoped(conn, ledger, identity, states) if strict
            else ordinary_scope(conn, ledger, identity, states=states)):
        return []
    start = activation(conn)
    if start is None:
        return []
    facts = _fact_labels(history)
    marks = {tuple(row[field] for field in SOURCE_FIELDS): row
             for row in conn.execute(f"SELECT * FROM {TABLE} WHERE thread_id=?", (identity,))}
    result = []
    for row in _rows(conn, identity, actor, kinds=COVERAGE_KINDS, own=True,
                     subjects=list(subjects) if subjects is not None else None):
        subject = tuple(row[field] for field in SOURCE_FIELDS)
        if subjects is not None and subject not in subjects:
            continue
        mark = marks.get(subject)
        if unclaimed and mark is not None and mark["reminder_claim"]:
            continue
        label = mark["classification"] if mark is not None else None
        if label == "query" or label in facts.get(subject, ()):
            continue
        source = _eligible(conn, ledger, identity, actor, row, start, strict=strict)
        if source is not None and (available is None or available(row)):
            result.append({"source": source, "classification": label,
                           "missing_action": f"save_{label}" if label else "classify"})
            if len(result) == limit:
                break
    return result


def card_exempt(conn, ledger, stream, generation):
    from thread_status import authorize_write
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
