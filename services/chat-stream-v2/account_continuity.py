"""Resolve account continuity from existing authenticated lifecycle records."""
import json

from store_assistant_binding import _binding_conn, _seat_conn


def primary_binding(runtime, conn):
    composite = getattr(runtime.server, "assistant_composite", None)
    if composite and composite.enabled and composite.env_config.direct_primary:
        return _binding_conn(conn, composite._env_binding(), name=composite.env_config.name, include_target=False)
    return {}


def _advisor_restore_source(conn, message):
    key = message.get("idempotency_key")
    if not isinstance(key, str) or not key.startswith("authority-restore:"):
        return None
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_authority_restore_episode'").fetchone():
        return None
    row = conn.execute(
        "SELECT stream_id,generation,payload,attempt_generation FROM v2_authority_restore_episode "
        "WHERE spawn_key=? AND state IN ('spawning','unresolved')", (key,),
    ).fetchone()
    if not row or row["attempt_generation"] != message.get("_session_generation"):
        return None
    payload = json.loads(row["payload"])
    actual = {key: value for key, value in message.items() if key not in {
        "_native_initial_prompt_path", "_defer_launch_token_stage", "objective_source",
    }}
    if payload.get("visibility") is None:
        actual.pop("visibility", None)
        payload.pop("visibility", None)
    if actual == payload:
        return row["stream_id"], row["generation"]
    return None


def _primary_restore_source(conn, message):
    key = message.get("idempotency_key")
    source = message.get("_account_resume_source")
    if not isinstance(key, str) or not key.startswith("assistant-restore:") or not source:
        return None
    row = conn.execute(
        "SELECT stream_id,generation FROM v2_assistant_restore_episode WHERE spawn_key=? "
        "AND attempt_generation=? AND claude_session_id=? AND state IN ('spawning','unresolved')",
        (key, message.get("_session_generation"), message.get("resume_session_id")),
    ).fetchone()
    if row and (row["stream_id"], row["generation"]) == source:
        return source
    return None


def transfer_intent(conn, message):
    from store_host_transfer import load

    target = f"{message.get('host')}:{message.get('session_name')}"
    part = conn.execute(
        "SELECT command_id,source,source_generation FROM v2_host_transfer_seats WHERE target=?", (target,),
    ).fetchone()
    if not part or message.get("idempotency_key") != f"transfer:{part['command_id']}:{message.get('session_name')}":
        return None, None
    intent = load(conn, part["command_id"])
    if not intent or intent["state"] != "preparing":
        return None, None
    return part, intent


def _source_pair(conn, message):
    auth = message.get("_auth_context") or {}
    service = auth.get("service_actor") if auth.get("service_authenticated") else None
    if service == "daemon:host-transfer":
        part, intent = transfer_intent(conn, message)
        if part:
            source = intent["sources"].get(part["source"]) or {}
            if source.get("session_generation") == part["source_generation"]:
                return (part["source"], part["source_generation"]), "transfer"
        return None, None

    if service == "daemon:scheduler":
        if pair := _advisor_restore_source(conn, message):
            return pair, "advisor_restore"
        if pair := _primary_restore_source(conn, message):
            return pair, "primary_restore"
        # Only the recovery handoff carries a verified predecessor identity.
        if not auth.get("token_verified") or not message.get("handoff"):
            return None, None
    elif service:
        return None, None

    if not auth.get("token_verified"):
        return None, None
    pair = auth.get("stream_id"), auth.get("session_generation")
    if not all(isinstance(value, str) and value for value in pair):
        return None, None
    if message.get("handoff") and message.get("handoff_from_stream_id") == pair[0]:
        return pair, "handoff"
    if not service and message.get("_account_resume_source") == pair:
        return pair, "resume"
    return None, None


def exempt_source(runtime, conn, binding, message):
    pair, path = _source_pair(conn, message)
    if pair is None:
        return None
    row = _seat_conn(conn, pair[0])
    if not row or row["session_generation"] != pair[1]:
        return None
    account = row.get("account_binding")
    if isinstance(account, str):
        account = json.loads(account)
    if not account or (account.get("provider"), account.get("pool_id")) != (binding.provider, binding.pool_id):
        return None
    if path == "primary_restore":
        primary = primary_binding(runtime, conn)
        allowed = pair == (primary.get("stream_id"), primary.get("generation"))
    elif path == "advisor_restore":
        rulings = getattr(runtime.server, "lane_rulings", None)
        advisor = rulings.binding_conn(conn) if rulings else {}
        allowed = pair == (advisor.get("stream_id"), advisor.get("generation"))
    else:
        allowed = pair in runtime._cap_exemptions_conn(conn)
    return pair if allowed else None
