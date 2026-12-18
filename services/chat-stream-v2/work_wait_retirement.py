"""One compatibility release only. Compare and retire a desk-verified observation."""
import json
from time import time as now

from sessions import VerbError
from store_lifecycle_authority import _actor, configured, front_desk_principal
from work_expected_waits import due_review_delivered_conn, epoch, row_conn
from work_waits import event_since, fingerprint, observation, retirement_key


def retire_conn(conn, msg, questions):
    auth = msg.get("_auth_context") or {}
    kind, actor, generation = _actor(auth)
    desk = front_desk_principal(conn, configured(conn))
    if (kind != "seat" or not desk or auth.get("scoped_principal") or auth.get("dot_principal")
            or (actor, generation) != (desk["stream_id"], desk["session_generation"])):
        raise VerbError("unauthorized", "Only the bound desk may retire an observation")
    spec = msg["spec_id"]
    row = row_conn(conn, spec)
    revisions = msg.get("revisions")
    member = observation(conn, spec, revisions, "blocked")
    if (not row or row != msg.get("expected") or row["wait_kind"] != "expected"
            or row["ended_at"] is not None or row["ended_reason"] is not None
            or not row["registered_at"] or not row["reason"] or not row["deferred_by"]
            or row["blocked_by_open"] != "[]" or not member or member.get("_blocked_by")
            or not (member.get("next_action_text") or "").strip()
            or member["next_action_text"] != msg.get("next_action")
            or not epoch(row["registered_at"]) <= now() < epoch(row["until_at"])
            or not row["reason"].strip() or not row["deferred_by"].strip()
            or any(opened for _, opened in questions.get(spec, ()))
            or event_since(conn, spec, epoch(row["registered_at"]), questions)
            or due_review_delivered_conn(conn, spec, row)
            or conn.execute("""SELECT 1 FROM v2_outbound_notices WHERE delivered_at IS NULL AND terminal_at IS NULL
                    AND json_extract(metadata,'$.spec_id')=? AND json_type(metadata,'$.tracking_causes')='array'""",
                            (spec,)).fetchone()
            or conn.execute("SELECT 1 FROM kv WHERE k=?", (retirement_key(spec),)).fetchone()):
        raise VerbError("wait_changed", "Recheck this observation and its review before retirement")
    # Keep only the continuous history boundary and a comparison digest across rollback.
    proof = {"start": row["registered_at"], "digest": fingerprint(
        revisions, member["next_action_text"], row["until_at"], row["reason"])}
    if now() >= epoch(row["until_at"]):
        raise VerbError("wait_changed", "Observation reached its deadline")
    conn.execute("INSERT INTO kv(k,v) VALUES (?,?)", (retirement_key(spec), json.dumps(proof)))
    conn.execute("DELETE FROM v2_work_item_deferrals WHERE spec_id=?", (spec,))
    return {"type": "work.wait.retire.ok", "spec_id": spec, "proof": proof}


async def retire(server, msg):
    if not isinstance(msg.get("spec_id"), str) or not getattr(server, "notify", None):
        raise VerbError("unavailable", "Observation history unavailable")
    async with server.notify.wait_question_input(msg["spec_id"]) as questions:
        return await server.store._external_work_txn(lambda conn: retire_conn(conn, msg, questions))
