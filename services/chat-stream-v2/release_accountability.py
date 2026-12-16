"""Per-item release results on the existing report, and the lead's generation-bound close request.

A report's optional ``details.release`` names each covered item once. Only the current
accountable lead may cover an item, and only an explicit deployment or acceptance certifies
closure. The publisher re-reads a close request under its writer lock and commits only while
that exact seat generation still holds the item.
"""
from __future__ import annotations

import json
import re
import time
import uuid

from store_specs import EXPLICIT_GRANTS, normalize_spec_ids
from store_watch_wake import _session
from work_attendance import attendance_desk_conn, attendance_rows_conn, item_lead_live, item_seat, release_ids
from work_report_freshness import ReportStatusRefusal

OUTCOMES = {"ready", "reviewed", "deployed", "accepted", "withdrawn"}
# Deployment is the shipped outcome; acceptance closes work with no runtime release.
CERTIFYING = {"deployed", "accepted"}
# A projection hands work off or tracks it; completion alone needs a certifying outcome.
OPERATIONS = {"completed", "deprecated", "tracked", "handed_off"}
REVISION = re.compile(r"[a-f0-9]{64}")
REF = 300


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_release_outcomes (
        report_id TEXT NOT NULL, spec_id TEXT NOT NULL, stream_id TEXT NOT NULL, generation TEXT NOT NULL,
        outcome TEXT NOT NULL, entry_json TEXT NOT NULL, accepted_at REAL NOT NULL,
        PRIMARY KEY (report_id, spec_id))""")
    conn.execute("CREATE INDEX IF NOT EXISTS v2_release_outcomes_spec ON v2_release_outcomes(spec_id, accepted_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_release_certifications (
        certification_id TEXT PRIMARY KEY, request_json TEXT NOT NULL, created_at REAL NOT NULL)""")
    # A carried grant consumes that exact predecessor generation's custody for good.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_release_transfers (
        spec_id TEXT NOT NULL, from_stream_id TEXT NOT NULL, from_generation TEXT NOT NULL,
        to_stream_id TEXT NOT NULL, recorded_at REAL NOT NULL,
        PRIMARY KEY (spec_id, from_stream_id, from_generation))""")


def record_transfers_conn(conn, rows, now):
    """Called in each session mutation transaction with the open leads' rows."""
    conn.executemany("INSERT OR IGNORE INTO v2_release_transfers VALUES (?,?,?,?,?)", [
        (grant["spec_id"], grant["carried_from"], grant["carried_generation"], row["stream_id"], now)
        for row in rows for grant in _grants(row)
        if grant.get("carried_from") and grant.get("carried_generation") and grant.get("spec_id")])


def _refs(value, field, spec, *, required=False):
    if value is None and not required:
        return []
    if (not isinstance(value, list) or len(value) > 20 or (required and not value)
            or any(not isinstance(ref, str) or not ref.strip() or len(ref) > REF for ref in value)):
        raise ReportStatusRefusal("report_release_invalid", spec, f"{field} must list 1-20 references"
                                  if required else f"{field} must list at most 20 references")
    return [ref.strip() for ref in value]


def _entry(raw):
    if not isinstance(raw, dict) or set(raw) - {"spec_id", "outcome", "candidate", "evidence", "installed", "withdraws"}:
        raise ReportStatusRefusal("report_release_invalid", None, "each release entry needs only spec_id, "
                                  "outcome, candidate, evidence, installed and withdraws")
    ids = normalize_spec_ids(spec_id=raw.get("spec_id")) if isinstance(raw.get("spec_id"), str) else []
    spec = ids[0] if ids else None
    outcome, candidate = raw.get("outcome"), raw.get("candidate")
    if not spec or outcome not in OUTCOMES:
        raise ReportStatusRefusal("report_release_invalid", spec, "name one spec and an outcome of "
                                  + ", ".join(sorted(OUTCOMES)))
    if not isinstance(candidate, str) or not candidate.strip() or len(candidate) > REF:
        raise ReportStatusRefusal("report_release_invalid", spec, "name the candidate identity")
    entry = {"spec_id": spec, "outcome": outcome, "candidate": candidate.strip(),
             # An acceptance stands on its review evidence; a deployment also on its readback.
             "evidence": _refs(raw.get("evidence"), "evidence", spec, required=outcome == "accepted"),
             # The certifying lead's own installed readback; retained builder or QA evidence cannot stand in.
             "installed": _refs(raw.get("installed"), "installed", spec, required=outcome == "deployed")}
    withdraws = raw.get("withdraws")
    if (outcome == "withdrawn") != (withdraws is not None):
        raise ReportStatusRefusal("report_release_invalid", spec, "a withdrawal, and only a withdrawal, "
                                  "cites the report it supersedes")
    if withdraws is not None:
        if not isinstance(withdraws, str) or not withdraws.strip() or len(withdraws) > 200:
            raise ReportStatusRefusal("report_release_invalid", spec, "withdraws names one report")
        entry["withdraws"] = withdraws.strip()
    return entry


def holder_cause(conn, stream, generation, spec):
    """None while this exact seat generation is the accountable lead for the item, else why not."""
    row = _session(conn, stream)
    if not row or row.get("status") != "open" or row.get("session_generation") != generation:
        return "generation_changed"
    try:
        desk = attendance_desk_conn(conn)
    except ValueError:
        return "authority_unverified"
    if not item_lead_live(row) or not item_seat(row, stream, desk):
        return "not_live_lead"
    return release_cause_conn(conn, stream, generation, spec)


def release_cause_conn(conn, stream, generation, spec):
    """None while this exact seat generation's grant for the item confers release, else why not.

    The one eligibility rule for certification, handoff, resume and regrant. It reads the seat's
    recorded role history, so a legacy grant on a seat whose role was changed after spawn confers
    nothing, and the durable transfers, so a handed-off generation never regains the item.
    """
    row = _session(conn, stream)
    if not row or row.get("session_generation") != generation:
        return "generation_changed"
    row["_role_set"] = conn.execute("SELECT 1 FROM v2_session_role WHERE host=? AND session_name=?",
                                    (row["host"], row["session_name"])).fetchone() is not None
    if spec not in release_ids(row):
        return "not_granted"
    # A true handoff moves the grant for good; closing or detaching the successor cannot return it.
    if conn.execute("SELECT 1 FROM v2_release_transfers WHERE spec_id=? AND from_stream_id=? AND from_generation=?",
                    (spec, stream, generation)).fetchone():
        return "handed_off"
    for other in attendance_rows_conn(conn, [spec]):
        if other["stream_id"] != stream and any(
                grant.get("spec_id") == spec and grant.get("carried_from") == stream
                and grant.get("carried_generation") == generation for grant in _grants(other)):
            return "handed_off"
    return None


def successor_grant(grant, role, cause):
    """A held grant as a successor generation holds it after a handoff or resume. A legacy grant
    records the role it was proved under; a grant its source could not release keeps attendance
    but carries `release_withheld` until a fresh eligible commission replaces it."""
    successor = dict(grant)
    if "grantee_role" not in successor:
        successor["grantee_role"] = "" if cause else str(role or "")
    successor.pop("release_withheld", None)
    return {**successor, **({"release_withheld": cause} if cause else {})}


def successor_grants_conn(conn, stream, generation, grants, role):
    """Each explicit grant of this source generation as its successor generation may hold it."""
    return [successor_grant(grant, role, release_cause_conn(conn, stream, generation, grant["spec_id"]))
            if isinstance(grant, dict) and grant.get("provenance") in EXPLICIT_GRANTS and grant.get("spec_id")
            else grant for grant in grants or []]


def _grants(row):
    raw = row.get("spec_binding_provenance")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    return [grant for grant in raw or [] if isinstance(grant, dict)]


def validate_release(conn, report, reporter, context, now):
    """Reject unauthorized, duplicate or malformed coverage before the report is stored."""
    details = report.get("details")
    if not isinstance(details, dict) or "release" not in details:
        return
    spec = None
    raw = details["release"]
    if report.get("status") != "done" or not isinstance(raw, list) or not 1 <= len(raw) <= 50:
        raise ReportStatusRefusal("report_release_invalid", spec, "a release section is a done report's "
                                  "list of 1-50 items")
    entries, seen = [], set()
    stream, generation = reporter["stream_id"], reporter["session_generation"]
    if context.get("authenticated_generation") != generation:
        raise ReportStatusRefusal("report_release_unauthorized", None, "release needs the reporting "
                                  "seat's verified current generation")
    for item in raw:
        entry = _entry(item)
        if entry["spec_id"] in seen:
            raise ReportStatusRefusal("report_release_duplicate", entry["spec_id"], "each item appears once")
        seen.add(entry["spec_id"])
        cause = holder_cause(conn, stream, generation, entry["spec_id"])
        if cause:
            raise ReportStatusRefusal("report_release_unauthorized", entry["spec_id"],
                                      f"only its accountable lead may report its release ({cause})")
        if "withdraws" in entry and not conn.execute(
                "SELECT 1 FROM v2_release_outcomes WHERE report_id=? AND spec_id=? AND outcome IN ('deployed','accepted')",
                (entry["withdraws"], entry["spec_id"])).fetchone():
            raise ReportStatusRefusal("report_release_invalid", entry["spec_id"], "a withdrawal cites a "
                                      "recorded deployment or acceptance of the same item")
        entries.append(entry)
    for entry in entries:
        conn.execute("INSERT OR IGNORE INTO v2_release_outcomes VALUES (?,?,?,?,?,?,?)",
                     (report["report_id"], entry["spec_id"], stream, generation, entry["outcome"],
                      json.dumps(entry, separators=(",", ":"), sort_keys=True), now))
    details["release"] = entries


def _outcome(conn, report_id, spec):
    row = conn.execute("SELECT * FROM v2_release_outcomes WHERE report_id=? AND spec_id=?",
                       (report_id, spec)).fetchone()
    return {**dict(row), "entry": json.loads(row["entry_json"])} if row else None


def _withdrawn(conn, report_id, spec):
    return conn.execute("SELECT 1 FROM v2_release_outcomes WHERE spec_id=? AND outcome='withdrawn' "
                        "AND json_extract(entry_json,'$.withdraws')=?", (spec, report_id)).fetchone() is not None


def certify_conn(conn, msg, auth):
    """The accountable lead's own request to close one item at exact revisions, citing its release result."""
    from sessions import VerbError
    from store_lifecycle_authority import _actor

    kind, actor, generation = _actor(auth or {})
    if kind != "seat" or not generation or (auth or {}).get("scoped_principal") or (auth or {}).get("dot_principal"):
        raise VerbError("work_release_unauthorized", "requires a verified current lead seat")
    ids = normalize_spec_ids(spec_id=msg.get("spec_id")) if isinstance(msg.get("spec_id"), str) else []
    report_id, operation, expected = msg.get("report_id"), msg.get("operation"), msg.get("expected")
    if (not ids or not isinstance(report_id, str) or not report_id.strip() or operation not in OPERATIONS
            or not isinstance(expected, dict) or set(expected) != {"spec.md", "summary.md"}
            or not all(isinstance(value, str) and REVISION.fullmatch(value) for value in expected.values())):
        raise VerbError("work_release_invalid", "name one spec, its release report, an operation of "
                        + ", ".join(sorted(OPERATIONS)) + ", and both document revisions")
    spec = ids[0]
    outcome = _outcome(conn, report_id, spec)
    if outcome is None or (outcome["stream_id"], outcome["generation"]) != (actor, generation):
        raise VerbError("work_release_unauthorized", "cite your own current-generation release result for this item")
    if operation == "completed" and outcome["outcome"] not in CERTIFYING:
        raise VerbError("work_release_uncertified", "only a deployed or accepted outcome closes an item")
    if (cause := holder_cause(conn, actor, generation, spec)):
        raise VerbError("work_release_unauthorized", f"only the item's accountable lead may close it ({cause})")
    request = {"spec_id": spec, "report_id": report_id, "operation": operation,
               "expected": dict(sorted(expected.items())), "stream_id": actor, "generation": generation}
    body = json.dumps(request, separators=(",", ":"), sort_keys=True)
    prior = conn.execute("SELECT certification_id FROM v2_release_certifications WHERE request_json=?", (body,)).fetchone()
    certification = prior[0] if prior else uuid.uuid4().hex
    if not prior:
        conn.execute("INSERT INTO v2_release_certifications VALUES (?,?,?)", (certification, body, time.time()))
    return {"certification_id": certification, **request}


def certification_conn(conn, certification_id):
    """The publisher's commit-time recheck: the bound request plus current authority, never cached."""
    row = conn.execute("SELECT request_json FROM v2_release_certifications WHERE certification_id=?",
                       (certification_id,)).fetchone()
    if row is None:
        return {"known": False}
    request = json.loads(row[0])
    spec, report_id = request["spec_id"], request["report_id"]
    outcome = _outcome(conn, report_id, spec)
    cause = holder_cause(conn, request["stream_id"], request["generation"], spec)
    if not cause and outcome is None:
        cause = "release_missing"
    if not cause and request["operation"] == "completed" and _withdrawn(conn, report_id, spec):
        cause = "withdrawn"
    entry = outcome["entry"] if outcome else {}
    return {"known": True, "certified": cause is None, "cause": cause, "certification_id": certification_id,
            **request, "outcome": entry.get("outcome"), "candidate": entry.get("candidate"),
            "evidence": entry.get("evidence", []), "installed": entry.get("installed", [])}


def release_state_conn(conn, spec):
    """Any unwithdrawn deployment keeps the item shipped; a later acceptance cannot hide it."""
    rows = [row for row in conn.execute(
        "SELECT report_id,outcome,stream_id,accepted_at FROM v2_release_outcomes "
        "WHERE spec_id=? AND outcome IN ('deployed','accepted') ORDER BY accepted_at DESC, report_id DESC", (spec,))
        if not _withdrawn(conn, row["report_id"], spec)]
    shipment = next((row for row in rows if row["outcome"] == "deployed"), None)
    cited = shipment or (rows[0] if rows else None)
    return {"shipped": shipment is not None, "certified_outcome": rows[0]["outcome"] if rows else None,
            "report_id": cited["report_id"] if cited else None, "certified_by": cited["stream_id"] if cited else None}


def pending_closure_conn(conn, observe):
    """Shipped items still awaiting their terminal move; an unknown observation keeps the exception."""
    from work_item_tracking import item_lead_conn
    from store_work_index import effective_membership_conn

    try:
        desk = attendance_desk_conn(conn)
    except ValueError:
        desk = None
    items = []
    specs = [row[0] for row in conn.execute("SELECT DISTINCT spec_id FROM v2_release_outcomes "
                                            "WHERE outcome='deployed'")]
    for spec in specs:
        state = release_state_conn(conn, spec)
        if not state["shipped"]:
            continue
        observation = observe(spec)
        if observation["known"] and observation["status"] in {"completed", "deprecated"}:
            continue
        holders = sorted(row["stream_id"] for row in attendance_rows_conn(conn, [spec])
                         if not holder_cause(conn, row["stream_id"], row["session_generation"], spec))
        lead = item_lead_conn(conn, spec, effective_membership_conn(conn, spec_ids=[spec]))
        # Reassignment changes only who is reminded; the exception itself stays until closure.
        recipient = holders[0] if holders else lead[0] if lead else desk[0] if desk else None
        items.append({"spec_id": spec, "report_id": state["report_id"], "certified_by": state["certified_by"],
                      "status": observation["status"], "quality": "fresh" if observation["known"] else "unknown",
                      "recipient_stream_id": recipient})
    return sorted(items, key=lambda item: item["spec_id"])


def release_handlers(store):
    async def certify(msg):
        return {"type": "work.release.certify.ok", **await store._external_work_txn(
            lambda conn: certify_conn(conn, msg, msg.get("_auth_context") or {}))}

    return {"work.release.certify": certify}
