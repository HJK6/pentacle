"""An explicit operator choice on a closed draft shares ordinary USER admission."""
from dataclasses import replace
import json

import thread_composite as composite
import thread_record as record
import thread_registry as registry
import thread_start as start
import thread_tags as tags


def _choice(source, choice):
    invalid = ValueError("thread_closed_decision_invalid")
    if not isinstance(choice, dict) or choice.get("route") not in ("new", "existing", "reopen"):
        raise invalid
    keys = {"route", "expected_revision"}
    revision = choice.get("expected_revision")
    if not isinstance(revision, str) or not revision or len(revision) > 128:
        raise invalid
    if choice["route"] == "existing":
        keys.add("destination_id")
        target = choice.get("destination_id")
        if not isinstance(target, str) or target == source or not tags.THREAD_ID.fullmatch(target):
            raise invalid
    if set(choice) != keys:
        raise invalid
    return dict(choice, source_id=source)


def _destination(conn, ledger, actor, auth, key, body, decision):
    # Inside the same BEGIN IMMEDIATE as the USER, tags and receipt.
    if start._operator(ledger, auth) != actor:
        raise ValueError(composite.UNAUTHORIZED)
    registry.require_enabled(conn)
    source = decision["source_id"]
    parent = ledger.composite_stream
    composite._sources(conn, ledger, source)
    prior = composite.route(conn, key)
    if prior:
        if json.loads(prior["route_json"]).get("closed_decision") != decision:
            raise ValueError(composite.CONFLICT)
    else:
        if tags.setting(conn, tags.APPEND_V2) != "on":
            raise ValueError("thread_append_v2_disabled")
        registry.require_evolution(conn)
        row = conn.execute(registry.CURRENT + " AND t.thread_id=?", (parent, source)).fetchone()
        if (not row or row["state"] != "finished" or registry.canonical_thread_id(conn, source) != source
                or registry.revision(conn, source, ledger.questions_path) != decision["expected_revision"]):
            raise ValueError("thread_revision_conflict")
        if decision["route"] == "reopen":
            if ledger._authorize(conn, "thread.reopen", auth) != ("operator", actor, None):
                raise ValueError(composite.UNAUTHORIZED)
            registry.request(conn, parent, "thread.reopen", dict(thread_id=source, request_id="reopen:" + key,
                             expected_revision=decision["expected_revision"], reason="Resume with a message"),
                             actor, None, questions_path=ledger.questions_path)

    if decision["route"] == "new":
        dest = start._open(conn, ledger, auth, actor, parent, key, body)
        return replace(dest, decision=decision)
    target = decision.get("destination_id", source)
    if not prior and registry.canonical_thread_id(conn, target) != target:
        raise ValueError("thread_revision_conflict")
    return record.Destination(ledger, target, key, auth, decision=decision)


async def admit(ledger, args, auth):
    actor = start._operator(ledger, auth)
    identity, key = record._fields(args, "input", "closed_decision", "attachments", "voice")
    decision = _choice(identity, args["closed_decision"])
    message = await record.submission(ledger, args, auth)
    saved = await ledger.store.admit_assistant_composite_input(
        stream_id=ledger.composite_stream, input_identity=key, input_request_id=key, actor_stream_id=actor,
        **message, reply_to_message_id=None, reply_to_question_id=None,
        operator_admission=lambda: start._operator(ledger, auth),
        open_thread=lambda conn: _destination(conn, ledger, actor, auth, key, message["body"], decision))
    return dict(request_id=key, thread_id=identity, destination_thread_id=saved["stream_id"].removeprefix("thread:"),
                **record._response(saved))


def resolve(conn, ledger, auth, source, key, saved):
    # The caller already verified the source and operator. Never disclose a
    # destination through the source unless it is still independently readable.
    metadata = json.loads(saved["route_json"])
    decision = metadata["closed_decision"]
    if not isinstance(decision, dict) or decision.get("source_id") != source:
        return {"state": "unknown"}
    target = metadata["thread_id"]
    dest = composite.ThreadSource(ledger, target, key)
    _choice(source, {key: value for key, value in decision.items() if key != "source_id"})
    if ((decision["route"] == "reopen") != (source == target)
            or decision.get("destination_id", target) != target
            or (decision["route"] == "new") != start.is_start(saved, ledger.composite_stream, target)
            or metadata.get("parent") != ledger.composite_stream or saved["stream_id"] != dest.stream
            or saved["dispatch_id"] != dest.route_id or not composite._admission_proven(conn, saved, dest)):
        raise ValueError("thread_ledger_source_unavailable")
    record.operator(ledger, auth)
    return dict(destination_thread_id=target, **record._response(saved))
