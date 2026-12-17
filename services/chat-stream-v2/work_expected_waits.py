"""Expected waits: a scheduled observation kept on a blocked item's existing deferral row.

A row with ``wait_kind='expected'`` is a registered observation; any other row is an
ordinary reminder deferral. Validity is derived here once, from the current
observation and the row, and every reader (tracking, projection, brief, CLI) uses it.
An early end keeps the row and moves ``until_at`` to the end time, so the existing
due path in item tracking delivers the review at once and a renewal must wait for it.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json

WAIT_KIND = "expected"
MAX_DAYS = 60
COLUMNS = (("wait_kind", "TEXT"), ("registered_at", "TEXT"), ("blocked_by_open", "TEXT"),
           ("ended_at", "TEXT"), ("ended_reason", "TEXT"))
FAILURE_STATUSES = frozenset({"error", "aborted"})
TERMINAL = frozenset({"completed", "deprecated"})
ROW_FIELDS = "spec_id,until_at,deferred_by,reason,wait_kind,registered_at,blocked_by_open,ended_at,ended_reason"


def epoch(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def wire_time(stamp):
    """Lane wire timestamps are whole-second UTC with a Z suffix, as every client parser expects."""
    return datetime.fromtimestamp(int(epoch(stamp)), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def ensure_schema(conn) -> None:
    """Additive nullable columns; rows written before them stay ordinary deferrals."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(v2_work_item_deferrals)")}
    for column, ddl in COLUMNS:
        if column not in present:
            conn.execute(f"ALTER TABLE v2_work_item_deferrals ADD COLUMN {column} {ddl}")


def rows_conn(conn, spec_ids) -> dict:
    ids = list(dict.fromkeys(spec_ids))
    rows = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        rows.update((row[0], dict(zip(ROW_FIELDS.split(","), row))) for row in conn.execute(
            f"SELECT {ROW_FIELDS} FROM v2_work_item_deferrals WHERE wait_kind=? "
            f"AND spec_id IN ({','.join('?' * len(chunk))})", (WAIT_KIND, *chunk)))
    return rows


def row_conn(conn, spec_id):
    row = conn.execute(f"SELECT {ROW_FIELDS} FROM v2_work_item_deferrals WHERE spec_id=?", (spec_id,)).fetchone()
    return dict(zip(ROW_FIELDS.split(","), row)) if row else None


def has_next_action(member) -> bool:
    text = member.get("next_action_text")
    return isinstance(text, str) and bool(text.strip())


def view(member: dict, now_iso: str, *, index_available: bool, questions=None):
    """The one wait verdict: waiting, due, ended, question or unverified; None for no expected wait."""
    row = member.get("_wait")
    if not row:
        return None
    result = {"until": wire_time(row["until_at"]), "reason": row["reason"], "by": row["deferred_by"],
              "registered_at": wire_time(row["registered_at"]) if row["registered_at"] else None}
    fresh = index_available and (member.get("observation") or {}).get("quality") == "fresh"
    if not fresh or member.get("status") != "blocked":
        state = "unverified"
    elif row.get("ended_at"):
        state = "ended"
        result["ended_reason"] = row["ended_reason"]
    elif epoch(now_iso) >= epoch(row["until_at"]):
        state = "due"
    elif not has_next_action(member):
        state, result["ended_reason"] = "ended", "next_action_missing"
    elif questions is not None and (questions.get(member["spec_id"]) or {}).get("count"):
        state = "question"
    else:
        state = "waiting"
    return {"state": state, **result}


def deferring(row, member, now, *, available=True) -> bool:
    """Whether a deferral row still holds the blocked reminder at epoch ``now``.

    An ordinary reminder holds until its time. An expected wait holds only while the shared
    verdict would read it as waiting: a fresh observation of a blocked item with a next check.
    """
    if not row or not row.get("until_at") or now >= epoch(row["until_at"]):
        return False
    if row.get("wait_kind") != WAIT_KIND:
        return True
    return (available and (member.get("observation") or {}).get("quality") == "fresh"
            and member.get("status") == "blocked" and not row.get("ended_at") and has_next_action(member))


def due_context(row):
    if row.get("wait_kind") != WAIT_KIND:
        return f"Deferred by {row['deferred_by']} until {row['until_at']}. Now due. {row['reason']}"
    if row.get("ended_at"):
        return (f"Expected wait registered by {row['deferred_by']} ended early at {row['ended_at']} "
                f"({row['ended_reason']}). {row['reason']}")
    return f"Expected wait registered by {row['deferred_by']} until {row['until_at']} is due for review. {row['reason']}"


def renew_action(spec_id):
    return (f"after reviewing the current evidence, renew the expected wait with agent-orch work defer {spec_id} "
            "--expected-wait --renew --until <time> --reason <text> and record the new reason and date in Tracking")


def end_conn(conn, spec_id, reason, stamp) -> bool:
    """End an active expected wait now; the existing due path then returns it for review."""
    return bool(conn.execute(
        """UPDATE v2_work_item_deferrals SET ended_at=?,ended_reason=?,
           until_at=CASE WHEN julianday(until_at) > julianday(?) THEN ? ELSE until_at END
           WHERE spec_id=? AND wait_kind=? AND ended_at IS NULL""",
        (stamp, reason, stamp, stamp, spec_id, WAIT_KIND)).rowcount)


def _decoded(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def report_specs(report) -> set:
    """Specs a report is explicitly scoped to: its exclusive attribution, else a single qualified spec."""
    attribution = ((_decoded(report.get("usage_snapshot")) or {}).get("attribution") or {})
    if attribution.get("mode") == "exclusive_primary" and attribution.get("spec_id"):
        return {attribution["spec_id"]}
    qualified = _decoded(report.get("provenance_qualified_spec_ids")) or []
    return set(qualified) if isinstance(qualified, list) and len(qualified) == 1 else set()


def end_for_report_conn(conn, report) -> list:
    """An accepted failure report scoped to a waiting item ends that observation early."""
    if report.get("status") not in FAILURE_STATUSES:
        return []
    created = float(report.get("created_at") or 0)
    ended = []
    for spec_id in sorted(report_specs(report)):
        row = row_conn(conn, spec_id)
        if (row and row["wait_kind"] == WAIT_KIND and not row["ended_at"]
                and created >= epoch(row["registered_at"])
                and end_conn(conn, spec_id, f"report {report['status']} {report['report_id']}", iso(created))):
            ended.append(spec_id)
    return ended


def end_invalid_conn(conn, stamp, question_specs=None) -> list:
    """Persist early ends the current observation proves: no next action, an open question, a finished dependency."""
    from store_work_index import _decode_observations, _state_conn

    rows = [dict(zip(ROW_FIELDS.split(","), row)) for row in conn.execute(
        f"SELECT {ROW_FIELDS} FROM v2_work_item_deferrals WHERE wait_kind=? AND ended_at IS NULL", (WAIT_KIND,))]
    if not rows:
        return []
    state = _state_conn(conn)
    if not state.get("available"):
        return []
    deps = {dep for row in rows for dep in json.loads(row["blocked_by_open"] or "[]")}
    records = _decode_observations(conn, [row["spec_id"] for row in rows] + sorted(deps), state)
    ended = []
    for row in rows:
        spec_id = row["spec_id"]
        member = (records.get(spec_id) or {}).get("member") or {}
        if member.get("observation", {}).get("quality") != "fresh" or member.get("status") != "blocked":
            continue
        reason = None
        if not has_next_action(member):
            reason = "next_action_missing"
        elif question_specs is not None and spec_id in question_specs:
            reason = "operator_question"
        else:
            for dep in json.loads(row["blocked_by_open"] or "[]"):
                dep_member = (records.get(dep) or {}).get("member") or {}
                if (dep_member.get("observation", {}).get("quality") == "fresh"
                        and (dep_member.get("terminal") in TERMINAL or dep_member.get("status") in TERMINAL)):
                    reason = f"dependency_finished {dep}"
                    break
        if reason and end_conn(conn, spec_id, reason, stamp):
            ended.append(spec_id)
    return ended


def open_dependencies_conn(conn, record, state) -> list:
    """Tracked blocked_by items not yet finished at registration; a later finish ends the wait."""
    from store_work_index import _decode_observations

    deps = (record.get("last_good") or {}).get("_blocked_by") or []
    if not isinstance(deps, list):
        return []
    records = _decode_observations(conn, [d for d in deps if isinstance(d, str)], state)
    return sorted(dep for dep, rec in records.items()
                  if rec["member"].get("terminal") not in TERMINAL and rec["member"].get("status") not in TERMINAL)


def due_review_delivered_conn(conn, spec_id, row) -> bool:
    """Whether the review for this exact due occurrence reached its recipient."""
    deferral = [row["until_at"], row["deferred_by"], row["reason"]]
    for metadata, in conn.execute(
            """SELECT metadata FROM v2_outbound_notices WHERE delivered_at IS NOT NULL
               AND episode_id >= ? AND episode_id < ?""", (spec_id + "/", spec_id + "0")):
        meta = json.loads(metadata or "{}")
        if meta.get("spec_id") == spec_id and "lead_notice_id" not in meta and any(
                cause.get("condition") == "blocked_idle" and cause.get("deferral") == deferral
                for cause in meta.get("tracking_causes") or ()):
            return True
    return False


# Bounded for the brief; expected waits are few, and the count says when it is capped.
SUMMARY_LIMIT = 200
SUMMARY_SQL = (f"SELECT {','.join('d.' + field for field in ROW_FIELDS.split(','))},o.record_json,"
               "(SELECT state_json FROM v2_work_index_state WHERE singleton=1) AS index_state_json "
               "FROM v2_work_item_deferrals d LEFT JOIN v2_work_item_observations o USING (spec_id) "
               f"WHERE d.wait_kind='{WAIT_KIND}' ORDER BY julianday(d.until_at),d.spec_id LIMIT {SUMMARY_LIMIT + 1}")


def summary(rows, now_iso, limit=5) -> dict:
    """Brief facts by the shared verdict: valid waits by next check, returned ones, and those it cannot verify."""
    capped = len(rows) > SUMMARY_LIMIT
    rows = sorted(rows[:SUMMARY_LIMIT], key=lambda row: (epoch(row["until_at"]), row["spec_id"]))
    groups = {"waiting": [], "returned": [], "unverified": []}
    for row in rows:
        member = dict((_decoded(row.get("record_json")) or {}).get("member") or {}, _wait=row)
        available = bool((_decoded(row.get("index_state_json")) or {}).get("available"))
        state = view(member, now_iso, index_available=available)["state"]
        groups["waiting" if state == "waiting" else "returned" if state in ("due", "ended") else "unverified"].append(row)
    pending, returned = groups["waiting"], groups["returned"]
    return {"waiting": len(pending), "returned": len(returned), "unverified": len(groups["unverified"]),
            "returned_rows": returned[:limit], "next_check": pending[0]["until_at"] if pending else None,
            "capped": capped}
