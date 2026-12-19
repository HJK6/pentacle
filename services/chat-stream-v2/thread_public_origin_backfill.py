"""Conservative, read-only evidence checks for pre-standing public origins.

This module does not mutate the database. Any later backfill must rerun these
checks in its write transaction and is subject to the release owner's gate.
"""

import json
from datetime import datetime, timezone

import thread_direct
import thread_registry


def _instant(value):
    if type(value) in (int, float):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if not isinstance(value, str):
        raise ValueError("thread_origin_evidence_invalid")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("thread_origin_evidence_invalid")
    return parsed


def _binding_interval(conn, binding_name, opening):
    rows = conn.execute("""SELECT audit_id,request_id,binding_name,old_binding_json,new_binding_json,created_at
        FROM v2_assistant_rebind_audit WHERE outcome='ok' AND (binding_name=? OR binding_name IS NULL)
        ORDER BY audit_id""", (binding_name,)).fetchall()
    created = _instant(opening["created_at"])
    for left, right in zip(rows, rows[1:]):
        if left["binding_name"] != binding_name or right["binding_name"] != binding_name:
            continue
        try:
            start, end = _instant(left["created_at"]), _instant(right["created_at"])
            new, old = json.loads(left["new_binding_json"]), json.loads(right["old_binding_json"])
            pair = (opening["actor"], opening["actor_generation"])
            if not (start < created < end and pair == (new.get("stream_id"), new.get("generation"))
                    == (old.get("stream_id"), old.get("generation"))
                    and type(new.get("revision")) is int and new["revision"] == old.get("revision")):
                continue
            # Recovery, host transfer and restore can change the binding
            # outside the rebind audit; any such interval is ambiguous.
            changes = conn.execute("""SELECT created_at,action,request_id,target_stream_id,target_generation,caller_claims
                FROM v2_lifecycle_authority_audit
                WHERE result='applied' AND action IN ('fd_binding_change','host_transfer')""").fetchall()
            def conflicting(row):
                if not start < _instant(row["created_at"]) < end:
                    return False
                claims = json.loads(row["caller_claims"] or "{}")
                # The lifecycle row for the left endpoint can be timestamped
                # just after its companion rebind row in the same transaction.
                same_left_transition = (row["action"] == "fd_binding_change"
                    and row["request_id"] and row["request_id"] == left["request_id"]
                    and (row["target_stream_id"], row["target_generation"]) == pair
                    and claims.get("binding_revision") == new["revision"])
                return not same_left_transition
            if any(conflicting(row) for row in changes):
                continue
            return True
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
            continue
    return False


def verify(conn, stream, binding_name, identity):
    """Return the opening event only when all available legacy evidence agrees."""
    denied = ValueError("thread_origin_evidence_invalid")
    if not all(isinstance(x, str) and x for x in (stream, binding_name, identity)):
        raise denied
    thread = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (identity,)).fetchone()
    openings = conn.execute("""SELECT sequence,actor,actor_generation,created_at FROM v2_thread_events
        WHERE thread_id=? AND operation='opened'""", (identity,)).fetchall()
    if (thread is None or thread["stream_id"] != stream or len(openings) != 1
            or not openings[0]["actor"] or not openings[0]["actor_generation"]
            or openings[0]["actor"].startswith("operator:")
            or thread_direct.audience(conn, identity) is not None):
        raise denied
    try:
        if thread_registry.thread_source_ids(conn, identity) != [identity] or not _binding_interval(
                conn, binding_name, openings[0]):
            raise denied
        # An alias/merge or linked source anywhere in the history is not an
        # eligible simple legacy source, even if its latest state was undone.
        if conn.execute("""SELECT 1 FROM v2_thread_lifecycle_events l JOIN v2_thread_events e USING(sequence)
            WHERE e.thread_id=? OR l.survivor_id=? LIMIT 1""", (identity, identity)).fetchone():
            raise denied
        subjects = conn.execute("""SELECT subject_kind,subject_stream,subject_id FROM v2_thread_tags
            WHERE target_kind='thread' AND target_id=?""", (identity,)).fetchall()
        if not any(tag["subject_kind"] == "operator_message" for tag in subjects):
            raise denied
        for tag in subjects:
            kind, source, key = tuple(tag)
            if source != stream or kind not in {"operator_message", "publication"}:
                raise denied
            if conn.execute("""SELECT 1 FROM v2_thread_tags WHERE subject_kind=? AND subject_stream=?
                AND subject_id=? AND target_kind='thread' AND target_id<>? LIMIT 1""",
                            (kind, source, key, identity)).fetchone():
                raise denied
            entry = conn.execute("""SELECT source_missing FROM v2_thread_entries WHERE subject_kind=?
                AND subject_stream=? AND subject_id=?""", (kind, source, key)).fetchone()
            if entry is None or entry["source_missing"]:
                raise denied
            if kind == "operator_message":
                row = conn.execute("""SELECT operator_origin,actor_stream_id,route_json FROM v2_assistant_composite_routes
                    WHERE stream_id=? AND input_identity=?""", (source, key)).fetchone()
                if (row is None or row["operator_origin"] != "registered_operator_ws_v1"
                        or not isinstance(row["actor_stream_id"], str)
                        or not row["actor_stream_id"].startswith("operator:")
                        or json.loads(row["route_json"] or "{}").get("desk_dispatch")):
                    raise denied
            else:
                row = conn.execute("""SELECT publish_kind,reply_to_question_id,attachment_ids_json,evidence_refs_json
                    FROM v2_assistant_composite_publications WHERE stream_id=? AND publication_key=?
                    AND merged_into_event_id IS NULL""", (source, key)).fetchone()
                if (row is None or row["publish_kind"] not in ("prose", "status") or row["reply_to_question_id"]
                        or row["attachment_ids_json"] not in (None, "", "[]", "null")
                        or row["evidence_refs_json"] not in (None, "", "[]", "null")):
                    raise denied
    except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise denied from exc
    return dict(openings[0])


def apply_verified(conn, stream, binding_name, identities, *, preimage_verified, pre_standing_verified):
    """Recheck every selected identity inside a release-owned write transaction.

    The caller must independently verify a reversible preimage and the
    pre-standing release boundary. Neither condition is inferred from a
    missing table. This helper is not a wire verb or deployment operation.
    """
    import thread_public_append

    if (not conn.in_transaction or not callable(preimage_verified) or not callable(pre_standing_verified)
            or preimage_verified(conn) is not True or pre_standing_verified(conn) is not True
            or not isinstance(identities, list) or not identities
            or any(not isinstance(identity, str) or not identity for identity in identities)
            or len(set(identities)) != len(identities)):
        raise ValueError("thread_origin_backfill_unavailable")
    proven = [(identity, verify(conn, stream, binding_name, identity)) for identity in identities]
    for identity, opening in proven:
        if conn.execute("SELECT 1 FROM v2_thread_public_origins WHERE thread_id=?", (identity,)).fetchone():
            raise ValueError("thread_origin_backfill_conflict")
        thread_public_append.record_public_open(conn, stream, identity, opening["actor"], opening["actor_generation"])
    return len(proven)
