"""Per-thread coverage facts for verified inputs, independently of status history."""

import json
import sqlite3

from retention import RetentionError

import thread_direct
import thread_home
import thread_leads
import thread_organization as organization
import thread_registry as registry
import thread_tags as tags

LABELS = frozenset({"decision", "objective", "query"})
ACTIVATION = "thread.status.enforcement.activation"
TABLE = "v2_thread_status_coverage"
INPUT_KINDS = ("operator_message", "direct_message")
COVERAGE_KINDS = (*INPUT_KINDS, "answer", "report")
SOURCE_ERRORS = (RetentionError, ValueError, sqlite3.Error, OSError, KeyError, TypeError)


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


def enabled(conn):
    return tags.setting(conn, tags.STATUS_ENFORCEMENT) == "on"


def activate(conn):
    from thread_status import _frontier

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
    from thread_status import _input_position, _resolve_row

    source = _resolve_row(conn, ledger, actor, row)
    if source is None:
        return None
    if row["subject_kind"] in INPUT_KINDS:
        if row["author"] != "operator":
            return None
        try:
            position = _input_position(conn, row)
            if position is not None and position[0] == "receipts":
                receipts = tags.receipt_rows(conn, row["subject_id"], row["subject_stream"]).fetchall()
                landed = next((receipt for receipt in receipts if receipt["receipt_rowid"] == position[1]), None)
                if not landed or not tags.direct_receipt(landed) or not landed["receipt_id"]:
                    return None
                claims = [receipt["receipt_rowid"] for receipt in receipts
                          if receipt["receipt_id"] == landed["receipt_id"]
                          and receipt["actor_trusted"] == 1 and receipt["actor_stream_id"] == landed["actor_stream_id"]]
                position = ("receipts", min(claims)) if claims else None
            if position is not None and position[1] > start["frontier"][position[0]]:
                return source
        except SOURCE_ERRORS:
            pass
    elif tags.instant(source["happened_at"]) > tags.instant(start["saved_at"]):
        if row["subject_kind"] == "answer":
            from thread_milestones import _question_page, _review
            question = _question_page(ledger, [row]).get(row["subject_id"])
            try:
                result = _review(conn, ledger, row, question, thread_id)
                if result and result["kind"] == "design_result" and result["outcome"] == "approved":
                    return source
            except SOURCE_ERRORS:
                pass
        elif row["subject_kind"] == "report":
            from thread_source_events import report_source, report_entry
            report = report_source(conn, row["subject_id"])
            entry = report_entry(report)
            if (report and entry and entry.kind == "report" and entry.detail == "done"
                    and report["provenance_version"] == "v1" and report["session_generation"]
                    and report["session_generation"] == report["provenance_generation"]
                    and entry.subject == tuple(row[field] for field in
                                               ("subject_kind", "subject_stream", "subject_id"))):
                return source
    return None


def eligible_source(conn, ledger, thread_id, actor, subject):
    from thread_status import _rows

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


def file_bart(conn, ledger, subject, hints, actor, generation):
    if not enabled(conn):
        return
    for identity, label in hints.items():
        if ordinary_scope(conn, ledger, identity) and eligible_source(conn, ledger, identity, actor, subject):
            _mark(conn, identity, subject, label, "desk", actor, generation)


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


def pending(conn, ledger, identity, actor, history):
    from thread_status import SOURCE_FIELDS, _rows

    if not ordinary_scope(conn, ledger, identity):
        return []
    start = activation(conn)
    if start is None:
        return []
    facts = _fact_labels(history)
    marks = {tuple(row[field] for field in SOURCE_FIELDS): row["classification"]
             for row in conn.execute(f"SELECT * FROM {TABLE} WHERE thread_id=?", (identity,))}
    result = []
    for row in _rows(conn, identity, actor, kinds=COVERAGE_KINDS):
        subject = tuple(row[field] for field in SOURCE_FIELDS)
        label = marks.get(subject)
        if label == "query" or label in facts.get(subject, ()):
            continue
        source = _eligible(conn, ledger, identity, actor, row, start)
        if source is not None:
            result.append({"source": source, "classification": label,
                           "missing_action": f"save_{label}" if label else "classify"})
            if len(result) == 10:
                break
    return result
