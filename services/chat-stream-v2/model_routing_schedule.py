"""Persisted routing intent and dispatch provenance for durable schedules."""

from __future__ import annotations

import json
import sqlite3

from sessions import VerbError
from store_host_transfer import authority_state
import store_lifecycle_authority as lifecycle
from store_specs import session_row_conn


TUPLE_FIELDS = frozenset({
    "provider", "model", "effort", "requested_provider", "requested_model", "requested_effort",
    "schema", "spawn_profile", "catalog_version", "resolution_source",
})
QA_FIELDS = ("qa_spec_id", "qa_surface", "qa_cycle")


def install(conn: sqlite3.Connection) -> None:
    """Add nullable fields after the existing scheduling tables are installed."""
    for table in ("v2_schedules", "v2_recurring_schedules"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "routing_template_json" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN routing_template_json TEXT "
                         "CHECK(json_valid(routing_template_json))")
        if "routing_pause_code" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN routing_pause_code TEXT")
        if "start_thread_json" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN start_thread_json TEXT")


def seat_binding(auth: dict, seat: dict, actor: str) -> dict:
    generation = auth.get("session_generation")
    if (auth.get("token_verified") is not True or auth.get("stream_id") != actor
            or not generation or seat.get("session_generation") != generation):
        raise VerbError("model_routing_schedule_owner_stale", "a current schedule owner generation is required")
    return {"kind": "seat", "stream_id": actor, "session_generation": generation,
            "provider": seat.get("provider"), "effective_model": seat.get("effective_model")}


def template(row: dict) -> dict | None:
    raw = row.get("routing_template_json")
    return json.loads(raw) if raw is not None else None


def validate_request(msg: dict) -> None:
    if "routing" in msg and (not isinstance(msg["routing"], dict) or TUPLE_FIELDS.intersection(msg)):
        raise VerbError("model_routing_schedule_intent", "supply a routing intent without spawn tuple fields")


def admitted_template(msg: dict, admission: dict, *, kind: str, actor: str,
                      seat: dict | None, prior: dict | None = None) -> dict | None:
    if "routing" not in msg:
        return None
    if not isinstance(admission.get("routing"), dict):
        raise VerbError("model_routing_schedule_intent", "schedule admission did not validate the routing intent")
    auth = msg.get("_auth_context") or {}
    if prior is not None:
        owner = prior["owner"]
    elif kind == "seat":
        owner = seat_binding(auth, seat or {}, actor)
    elif kind == "service" and auth.get("service_authenticated") is True and auth.get("service_actor") == actor:
        owner = {"kind": "service", "service_actor": actor}
    else:
        raise VerbError("model_routing_schedule_owner_stale", "the routing intent requires an authenticated owner")
    saved = {"intent": admission["routing"], "owner": owner,
             "qa": {key: msg[key] for key in QA_FIELDS if key in msg}}
    if admission.get("qa_owner_generation"):
        saved["qa"]["qa_owner_generation"] = admission["qa_owner_generation"]
    if "override" in saved["intent"]:
        if auth.get("operator_authenticated"):
            raise VerbError("model_routing_schedule_pin_stale", "a persistent pin requires the current bound front desk")
        saved["pin_actor"] = seat_binding(auth, seat or {}, str(auth.get("stream_id") or ""))
    return saved


def project(row: dict) -> None:
    saved = template(row)
    row.pop("routing_template_json", None)
    if row.get("routing_pause_code") is None:
        row.pop("routing_pause_code", None)
    if saved is not None:
        intent = saved["intent"]
        row["routing"] = {key: intent[key] for key in ("version", "complexity", "risk", "expected_revision")
                          if key in intent}
        row["routing_pinned"] = "override" in intent


def _current_seat(conn: sqlite3.Connection, binding: dict) -> dict:
    stream_id = str(binding.get("stream_id") or "")
    host, sep, name = stream_id.partition(":")
    row = session_row_conn(conn, host, name) if sep else None
    generation = binding.get("session_generation")
    if (not row or row["status"] != "open" or not generation or row["session_generation"] != generation
            or authority_state(conn, stream_id, generation)
            or row.get("provider") != binding.get("provider")
            or row.get("effective_model") != binding.get("effective_model")
            or row.get("routing_integrity") == "mismatch"):
        raise VerbError("model_routing_schedule_owner_stale", "the admitting schedule generation is no longer current")
    return {**row, "kind": "seat"}


def check_pin(conn: sqlite3.Connection, binding: dict) -> dict:
    current = _current_seat(conn, binding)
    if not lifecycle.configured(conn) or not lifecycle.holder_is(
        conn, current["stream_id"], current["session_generation"]
    ):
        raise VerbError("model_routing_schedule_pin_stale", "a persistent pin requires the current bound front desk")
    return current


def verify_template(conn: sqlite3.Connection, saved: dict) -> None:
    if saved["owner"]["kind"] == "seat":
        _current_seat(conn, saved["owner"])
    if "pin_actor" in saved:
        check_pin(conn, saved["pin_actor"])


def _sealed(conn: sqlite3.Connection, host: str, key: str, request_id: str) -> bool:
    admissions = {
        tuple(row)
        for table in ("v2_stream_reservations", "v2_spawn_outcomes", "v2_spawn_cancellations")
        for row in conn.execute(
            f"SELECT session_name,request_id FROM {table} WHERE host=? AND idempotency_key=?",
            (host, key),
        )
    }
    return len(admissions) == 1 and next(iter(admissions))[1] == request_id


def schedule_dispatch(conn: sqlite3.Connection, msg: dict, host: str, *, recheck: bool = False) -> dict | None:
    """Prove the scheduler's current exact claim, or return None for other flows.

    Fresh claims carry durable intent and requester provenance. A matching
    spawn admission seals the old decision for the existing replay path.
    """
    auth = msg.get("_auth_context") or {}
    key = msg.get("idempotency_key")
    if (auth.get("service_authenticated") is not True or auth.get("service_actor") != "daemon:scheduler"
            or not isinstance(key, str) or not key.startswith("schedule:")):
        return None
    record = conn.execute(
        "SELECT s.*, d.spawn_request_id FROM v2_schedules s "
        "JOIN v2_schedule_dispatches d USING (schedule_id,generation) "
        "WHERE d.spawn_key=? AND s.target_host=? AND s.state='firing' AND d.phase='dispatch_claimed'",
        (key, host),
    ).fetchone()
    if record is None or msg.get("host") != host or record["spawn_request_id"] != msg.get("request_id"):
        raise VerbError("model_routing_schedule_proof", "the scheduler claim does not match this dispatch")
    row = dict(record)
    saved = template(row)
    intent = saved["intent"] if saved is not None else None
    if saved is not None:
        if (json.dumps(msg.get("routing"), sort_keys=True) != json.dumps(intent, sort_keys=True)
                or TUPLE_FIELDS.intersection(msg)):
            raise VerbError("model_routing_schedule_proof", "the dispatch does not carry the saved routing intent")
    elif "routing" in msg or any(msg.get(field) != row[f"resolved_{field}"]
                                 for field in ("provider", "model", "effort")):
        raise VerbError("model_routing_schedule_proof", "the dispatch does not match the saved launch tuple")
    if any(msg.get(field) != row.get(field) for field in (
        "role", "phase", "account", "parent_stream_id", "handoff_from_stream_id", *QA_FIELDS
    )) or bool(msg.get("handoff")) != bool(row.get("handoff_from_stream_id")):
        raise VerbError("model_routing_schedule_proof", "the dispatch template changed")
    if msg.get("_qa_owner_generation") != row.get("qa_owner_generation"):
        raise VerbError("model_routing_schedule_proof", "the dispatch review owner changed")
    if msg.get("spec_ids") != json.loads(row["owner_spec_ids_json"]):
        raise VerbError("model_routing_schedule_proof", "the dispatch work binding changed")
    result = {"schedule_id": row["schedule_id"], "generation": row["generation"],
              "routing": intent, "owner": None, "pin_actor": None,
              "sealed": _sealed(conn, host, key, row["spawn_request_id"])}
    if saved is None or (result["sealed"] and not recheck):
        return result
    binding = saved["owner"]
    if binding["kind"] == "seat":
        if (auth.get("token_verified") is not True or auth.get("stream_id") != binding["stream_id"]
                or auth.get("session_generation") != binding["session_generation"]):
            raise VerbError("model_routing_schedule_proof", "the dispatch owner binding changed")
        owner = _current_seat(conn, binding)
        if row["handoff_from_stream_id"] not in (None, owner["stream_id"]):
            raise VerbError("model_routing_schedule_proof", "the dispatch handoff origin changed")
        if not set(msg["spec_ids"]).issubset(owner["qualified_spec_ids"]):
            raise VerbError("model_routing_schedule_owner_stale", "the schedule owner no longer holds its work binding")
        result["owner"] = owner
    elif binding["kind"] != "service" or auth.get("token_verified") or auth.get("stream_id"):
        raise VerbError("model_routing_schedule_proof", "the dispatch service binding changed")
    else:
        result["owner"] = {"kind": "service", "service_actor": binding["service_actor"]}
    if "override" in intent:
        result["pin_actor"] = check_pin(conn, saved.get("pin_actor") or {})
    return result
