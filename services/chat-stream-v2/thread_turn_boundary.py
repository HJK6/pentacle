"""Native answer ownership. An empty interval or a missing witness is never a terminal."""

from contextlib import closing
from itertools import chain
import json

from store_routing import thread_route_id
import thread_tags as tags


def _neighbors(conn, source, *, before=False):
    """Nearest inputs, finals and typed boundaries on either side, across retention."""
    archive = tags.archived_event_table(conn)
    op, direction, limit = ("<", "DESC", 1) if before else (">", "ASC", 3)
    events = []
    for table in ["main.session_event_tail"] + ([archive] if archive else []):
        events.extend(
            conn.execute(
                f"""SELECT event_id,event_json FROM {table}
            WHERE stream_id=? AND session_created_at=? AND event_id{op}? AND (
              json_extract(event_json,'$.kind') IN ('USER','TELL') OR
              json_extract(event_json,'$.raw.subtype') IN ('provider-turn-control','provider-turn-error') OR
              (json_extract(event_json,'$.kind')='ASSIST_TEXT' AND
               json_extract(event_json,'$.raw.phase')='final_answer'))
            ORDER BY event_id {direction} LIMIT ?""",
                (source["stream_id"], source["session_created_at"], source["event_id"], limit),
            )
        )
    return [
        json.loads(row["event_json"]) for row in sorted(events, key=lambda e: e["event_id"], reverse=before)[:limit]
    ]


def _start(event, transcript):
    raw = event.get("raw") or {}
    if (
        event.get("kind") == "SYSTEM"
        and raw.get("transport") == "codex-rollout"
        and raw.get("source_session_identity") == transcript
        and raw.get("subtype") == "provider-turn-control"
        and raw.get("native_turn_state") == "task_started"
    ):
        return raw.get("turn_id")


def failed_input(conn, reservation, *, successor=None):
    """Return the exact failed USER id only for one receipt and one matched native interval."""
    from thread_public_append import _matches_reservation, receiver_ack

    stream = reservation["lead_stream_id"]
    rows = tags.receipt_rows(conn, reservation["request_id"], stream)
    anchors = set()
    for row in rows:
        if (
            not _matches_reservation(row, reservation)
            or not row["submission_confirmed"]
            or not tags.direct_receipt(row)
        ):
            continue
        proof = json.loads(row["meta_json"]).get("_input_proof") or {}
        if proof.get("proof_generation") != reservation["lead_generation"]:
            return None
        anchors.add((row["receipt_id"], proof.get("proof_event_id"), proof.get("proof_session_created_at")))
    if len(anchors) != 1:
        return None
    receipt, anchor, birth = anchors.pop()
    if not receipt or type(anchor) is not int or not birth:
        return None
    claim = dict(
        stream_id=stream,
        generation=reservation["lead_generation"],
        request_id=reservation["request_id"],
        thread_id=reservation["thread_id"],
    )
    source = tags.bound_event(conn, anchor)
    if (
        not source
        or source["stream_id"] != stream
        or source["session_created_at"] != birth
        or source["event_kind"] != "USER"
    ):
        return None
    raw = json.loads(source["event_json"]).get("raw") or {}
    transcript = raw.get("source_session_identity")
    if not transcript or raw.get("transport") != "codex-rollout":
        return None
    prior = _neighbors(conn, source, before=True)
    turn = prior and _start(prior[0], transcript)
    following = _neighbors(conn, source)
    if not turn or not following:
        return None
    event = following[0]
    terminal = event.get("raw") or {}
    if (
        terminal.get("source_session_identity") != transcript
        or terminal.get("transport") != "codex-rollout"
        or terminal.get("turn_id") != turn
        or (event.get("kind"), terminal.get("subtype"), terminal.get("native_turn_state"))
        not in (
            ("ERROR", "provider-turn-error", "task_complete"),
            ("SYSTEM", "provider-turn-control", "turn_aborted"),
        )
    ):
        return None
    occurrence = receiver_ack(conn, claim, receipt)
    if not occurrence or tuple(occurrence.member_ids) != (anchor,):
        return None
    if successor is None:
        return anchor if len(following) == 1 else None
    if (
        len(following) != 3
        or successor["session_created_at"] != birth
        or json.loads(successor["event_json"]) != following[2]
    ):
        return None
    new_turn = _start(following[1], transcript)
    if (
        new_turn
        and new_turn != turn
        and (following[2].get("raw") or {}).get("source_session_identity") == transcript
    ):
        return anchor
    return None


def unanswered(conn, stream, generation, *, skip=None):
    return conn.execute(
        """SELECT * FROM v2_thread_public_appends
        WHERE lead_stream_id=? AND lead_generation=? AND reply_event_id IS NULL
        AND request_id IS NOT ? ORDER BY rowid""",
        (stream, generation, skip),
    )


def occupied(conn, stream, generation, *, skip=None):
    # A delivered route is itself an outstanding owner. Losing its native
    # reservation must not silently grant the next turn.
    if conn.execute(
        f"""SELECT 1 FROM {tags.ROUTE_TABLE}
            WHERE route_id GLOB 'thread-route-*' AND route_target=? AND route_target_generation=?
              AND delivery_state='landed' AND answered_by_event_id IS NULL
              AND error_code IS NOT 'failed_after_delivery' AND input_request_id IS NOT ? LIMIT 1""",
        (stream, generation, skip),
    ).fetchone():
        return True
    for row in unanswered(conn, stream, generation, skip=skip):
        terminal = conn.execute(
            """SELECT reply_state FROM v2_thread_filing_state
            WHERE source='reply' AND subject_stream=? AND subject_id=?""",
            (stream, row["request_id"]),
        ).fetchone()
        if terminal and terminal[0] == "failed_after_delivery":
            continue
        if conn.execute(
            f"""SELECT 1 FROM {tags.ROUTE_TABLE} WHERE dispatch_id=? AND delivery_state='failed'
                AND error_code='not_delivered'""",
            (thread_route_id(row["request_id"]),),
        ).fetchone():
            continue
        return True
    return False


def prior_failure_uncertain(conn, stream, generation, *, skip=None):
    """Recheck the last boundary on the history-capable writer only.

    A second control can arrive after filing, while the daemon is down or
    before acquiring the next fence. Never trust the old verdict in isolation.
    """
    previous = conn.execute(
        """SELECT p.*,f.reply_state FROM v2_thread_public_appends p
        LEFT JOIN v2_thread_filing_state f ON f.source='reply'
            AND f.subject_stream=p.lead_stream_id AND f.subject_id=p.request_id
        WHERE p.lead_stream_id=? AND p.lead_generation=? AND p.request_id IS NOT ?
          AND p.send_attempted=1 ORDER BY p.rowid DESC LIMIT 1""",
        (stream, generation, skip),
    ).fetchone()
    return (
        previous is not None
        and previous["reply_state"] == "failed_after_delivery"
        and failed_input(conn, previous) is None
    )


INPUT = "json_extract(event_json,'$.kind') IN ('USER','TELL')"
FINAL = """(json_extract(event_json,'$.kind')='ASSIST_TEXT' AND
    ((json_extract(event_json,'$.raw.transport')='claude-jsonl' AND json_extract(event_json,'$.raw.stop_reason')='end_turn')
    OR (json_extract(event_json,'$.raw.transport')='codex-rollout' AND json_extract(event_json,'$.raw.phase')='final_answer')))"""
CONTROL = "json_extract(event_json,'$.raw.subtype') IN ('provider-turn-error','provider-turn-control')"


def events(conn, stream, birth, predicate, limit, *, through=2**63-1):
    """Matching mainline events, newest first, read one at a time."""
    scope = "stream_id=? AND session_created_at=? AND event_id<=?"
    tables = {"main.session_event_tail": scope}
    archived = tags.archived_event_table(conn)
    if archived:
        # No archive index has the order of the events. Order their ids first, without their text.
        tables[archived] = f"event_id IN (SELECT event_id FROM {archived} WHERE {scope})"
    walks = []
    try:
        for table, within in tables.items():
            walks.append(conn.execute(f"""SELECT * FROM {table} WHERE {within} AND ({predicate})
                AND coalesce(json_extract(event_json,'$.raw.is_sidechain'),0)=0
                ORDER BY event_id DESC LIMIT ?""", (stream, birth, through, limit)))
        heads, newest = [walk.fetchone() for walk in walks], None
        for _ in range(limit):
            if newest is not None:
                heads = [walk.fetchone() if row and row["event_id"] == newest else row
                         for walk, row in zip(walks, heads)]
            newest = max((row["event_id"] for row in heads if row), default=None)
            if newest is None:
                return
            found, *copies = [row for row in heads if row and row["event_id"] == newest]
            if any(copy[field] != found[field] for copy in copies for field in ("event_json", "event_key", "identity")):
                raise ValueError("thread_status_event_proof_conflict")
            yield found
    finally:
        for walk in walks:
            walk.close()


def _kind(row):
    return json.loads(row["event_json"])["kind"]


def _is_final(row):
    return tags.is_turn_final(json.loads(row["event_json"]))


def _transcript(row):
    return (json.loads(row["event_json"]).get("raw") or {}).get("source_session_identity")


def _control_turn(row, state):
    event = json.loads(row["event_json"])
    raw = event.get("raw") or {}
    if (event["kind"] == "SYSTEM" and raw.get("transport") == "codex-rollout"
            and raw.get("subtype") == "provider-turn-control" and raw.get("native_turn_state") == state
            and isinstance(raw.get("turn_id"), str) and raw["turn_id"]):
        return raw["turn_id"]
    return None


def input_window(conn, stream, birth, *, final=None, same_transcript=False, native_receipts=False):
    """All mainline inputs since the preceding final, or no proof for an incomplete interval."""
    frontier = final["event_id"] - 1 if final else 2**63 - 1
    # The store keeps an error until its next call. An open read would keep its lock and snapshot as long.
    with closing(events(conn, stream, birth, f"{INPUT} OR {FINAL} OR {CONTROL}", 105, through=frontier)) as rows:
        return _input_window(rows, final, same_transcript, native_receipts)


def _input_window(rows, final, same_transcript, native_receipts):
    newest = next(rows, None)
    if newest is None:
        return None
    transcript = _transcript(final or newest)
    if not transcript:
        return None
    inputs, started, prior_completion, previous = [], None, None, None
    for seen, row in enumerate(chain([newest], rows), 1):
        if _transcript(row) != transcript:
            if same_transcript:
                continue
            return None
        if _is_final(row):
            previous = row
            break
        if prior_completion:
            return None
        if _kind(row) in ("USER", "TELL"):
            inputs.append(row)
        elif _control_turn(row, "task_started") and not started:
            started = row
        elif _control_turn(row, "task_complete") and inputs:
            prior_completion = row
        else:
            return None
    if (not inputs or len(inputs) > 100 or prior_completion and not previous
            or previous is None and seen == 105):
        return None
    ordered = [r for r in (previous, *reversed(inputs), final) if r is not None]
    if any(not r["event_ts"] for r in ordered):
        return None
    for a, b in zip(ordered, ordered[1:]):
        if tags.instant(a["event_ts"]) <= tags.instant(b["event_ts"]):
            continue
        # Only native filing verifies every request against its exact event ID.
        # A clock step between those inputs cannot change their transcript order.
        if not native_receipts or a is previous or b is final:
            return None
        for row in (a, b):
            event = json.loads(row["event_json"])
            if event["kind"] != "USER" or not event.get("request_id"):
                return None
    return list(reversed(inputs)), previous
