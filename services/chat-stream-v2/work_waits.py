"""Evidence for a scheduled observation. Its schedule belongs to the publisher."""
from __future__ import annotations

import hashlib
import json

from work_expected_waits import epoch, report_specs


def fingerprint(revisions, action, until, reason):
    payload = [revisions, " ".join(action.split()), epoch(until), reason]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def retirement_key(spec):
    return "work.wait.retired/" + spec


def event_since(conn, spec, start, questions, *, before=None):
    """Questions include resolved ones. Both histories use the same half-open UTC interval."""
    def covered(at):
        return start <= at and (before is None or at < before)

    if questions is None:
        raise ValueError("question history unavailable")
    for created, opened in questions.get(spec, ()):
        if covered(epoch(created)):
            return "operator_question"
    for row in conn.execute("""SELECT status,report_id,created_at,usage_snapshot,provenance_qualified_spec_ids
            FROM v2_reports WHERE status IN ('error','aborted') AND created_at>=?
            ORDER BY created_at,ledger_row_id""", (start,)):
        if covered(row["created_at"]) and spec in report_specs(dict(row)):
            return f"report {row['status']} {row['report_id']}"
    return None


def observation(conn, spec, revisions, status):
    from store_work_index import _decode_observations, _state_conn
    state = _state_conn(conn)
    record = _decode_observations(conn, [spec], state).get(spec) or {}
    member = record.get("member") or {}
    if (state.get("available") and member.get("observation", {}).get("quality") == "fresh"
            and member.get("status") == status and member.get("spec_id") == spec
            and isinstance(revisions, dict) and set(revisions) == {"spec.md", "summary.md"}
            and revisions == record.get("document_revisions")):
        return member
    return None


def allowed_conn(conn, check, questions):
    # A compatible reader installed before the switch must never authorize new writes.
    return False


async def check_reader(server, msg):
    from sessions import VerbError
    if not server._work_report_service_reader(msg):
        raise VerbError("unauthorized", "Wait checks require the publisher reader")
    check = msg.get("check")
    if (not isinstance(check, dict) or set(check) != {
            "spec_id", "source", "previous", "revisions", "next_action", "wait_until", "wait_set_at", "wait_reason"}
            or not isinstance(check["spec_id"], str) or not check["spec_id"]
            or any(not k.startswith("_") and k not in {"type", "request_id", "from_stream_id", "stream_token", "check"}
                   for k in msg)):
        raise VerbError("invalid_wait_check", "Supply one complete wait check")
    if not getattr(server, "notify", None):
        raise VerbError("unavailable", "Question history unavailable")
    async with server.notify.wait_question_input(check["spec_id"]) as questions:
        allowed = await server.store.read_feature(lambda conn: allowed_conn(conn, check, questions))
    return {"type": "work.wait.check.ok", "check": check, "allowed": allowed}
