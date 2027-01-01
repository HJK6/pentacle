"""Thread leads are derived from immutable events, including after a custody move."""

import json

import agent_stop
from store_assistant_binding import _seat_conn
from store_host_transfer import authority_state, transferred_seats
import store_work_lanes
import thread_tags as tags
from thread_lifecycle import LEAD_RELEASE_EVENTS, STATE_EVENTS, scheduled_deferral


class ThreadLeadError(ValueError):
    def __init__(self, code, reason=None):
        self.code = code
        super().__init__(f"{code}: {reason}" if reason else code)


# Only a set that is still the last binding decision counts. Keep broken
# records visible even in a reverse lookup, where the seat cannot be known.
BINDING_DECISION = f"""b.operation IN ('lead_set','lead_cleared',{LEAD_RELEASE_EVENTS})
        AND (b.operation<>'parked' OR json_extract(d.decision_json,'$.retains_staffing') IS NOT 1)"""
_RETAINED = f"""SELECT t.thread_id, l.lead_stream_id, l.lead_generation, e.sequence
    FROM v2_threads t JOIN v2_thread_events e ON e.sequence=(
        SELECT b.sequence FROM v2_thread_events b
        LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
        WHERE b.thread_id=t.thread_id AND {BINDING_DECISION}
        ORDER BY b.sequence DESC LIMIT 1)
    LEFT JOIN v2_thread_lead_events l ON l.sequence=e.sequence
    WHERE e.operation='lead_set'"""
_CURRENT = _RETAINED + f""" AND (SELECT operation FROM v2_thread_events WHERE thread_id=t.thread_id
    AND operation IN ({STATE_EVENTS}) ORDER BY sequence DESC LIMIT 1)
    IN ('opened','reopened','merge_undo_open')"""


def _binding(row):
    if not row["lead_stream_id"] or not row["lead_generation"]:
        raise ThreadLeadError("thread_lead_record_incomplete")
    return {"stream_id": row["lead_stream_id"], "generation": row["lead_generation"]}


def current_assignment(conn, thread_id, request_id=None, *, settling=False):
    """A fresh binding or a fresh merge invalidates earlier work references."""
    from thread_registry import thread_membership
    from thread_work import owner
    assigned, changed = owner(conn, thread_id, "request:" + request_id) if request_id else (thread_id, 0)
    effective, joined = thread_membership(conn, assigned)
    # Only final settlement may inspect a parked candidate. The answer
    # writer must still prove the exact in-flight authorization.
    deferred = settling and scheduled_deferral(conn, effective)
    query = _RETAINED if deferred else _CURRENT
    row = conn.execute(query + " AND t.thread_id=?", (effective,)).fetchone()
    if not row:
        return None
    binding = _binding(row)
    lane = store_work_lanes.open_accountable_lane_conn(conn, effective)
    if lane and store_work_lanes.lane_executor_conn(conn, lane, retained=deferred) != binding:
        return None
    return dict(binding, assignment_sequence=max(changed, joined, row["sequence"]))


def current_lead(conn, thread_id):
    row = conn.execute(_CURRENT + " AND t.thread_id=?", (thread_id,)).fetchone()
    return _binding(row) if row else None


def retained_lead(conn, thread_id):
    row = conn.execute(_RETAINED + " AND t.thread_id=?", (thread_id,)).fetchone()
    return _binding(row) if row else None


def last_lead(conn, thread_id):
    """Who led a reopened thread until it was finished, when a new agent can follow it here."""
    row = conn.execute(f"""SELECT b.sequence FROM v2_thread_events b
        LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
        WHERE b.thread_id=:thread AND b.operation='finished' AND b.sequence=(SELECT max(b.sequence) FROM v2_thread_events b
            LEFT JOIN v2_thread_lifecycle_events d USING(sequence) WHERE b.thread_id=:thread AND {BINDING_DECISION})
        AND (SELECT operation FROM v2_thread_events WHERE thread_id=:thread
            AND operation IN ({STATE_EVENTS}) ORDER BY sequence DESC LIMIT 1)='reopened'""", dict(thread=thread_id)).fetchone()
    lead = row and conn.execute("""SELECT lead_stream_id,lead_generation FROM v2_thread_events e
        JOIN v2_thread_lead_events l USING(sequence) WHERE e.thread_id=? AND e.sequence<? ORDER BY e.sequence DESC LIMIT 1""",
        (thread_id, row[0])).fetchone()
    if not lead or not lead["lead_stream_id"]:
        return None
    lead = _binding(lead)
    # An agent that went on to another thread, or handed its other work on, has its successor there and not here.
    went_on = lead_thread_of(conn, lead["stream_id"]) is not None or conn.execute(
        "SELECT 1 FROM v2_handoff_successors WHERE source_stream_id=? AND source_generation=?", tuple(lead.values())).fetchone()
    return None if went_on else lead


def terms(conn, thread_ids):
    """Each time an agent led one of these threads: the agent, from when, and until when if another decision followed.

    An agent that a replacement started exists for its thread alone. It has no beginning here, and it counts while the
    change runs or when it never led."""
    return [tuple(row) for row in conn.execute(f"""SELECT l.lead_stream_id,CASE WHEN EXISTS (
            SELECT 1 FROM v2_thread_replacements r WHERE r.thread_id=e.thread_id AND r.successor_stream=l.lead_stream_id)
            THEN '' ELSE e.created_at END,(SELECT b.created_at
            FROM v2_thread_events b LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
            WHERE b.thread_id=e.thread_id AND b.sequence>e.sequence AND {BINDING_DECISION} ORDER BY b.sequence LIMIT 1)
        FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence)
        WHERE e.operation='lead_set' AND l.lead_stream_id IS NOT NULL AND e.thread_id IN (SELECT value FROM json_each(:ids))
        UNION ALL SELECT r.successor_stream,'',r.settled_at FROM v2_thread_replacements r
        WHERE r.thread_id IN (SELECT value FROM json_each(:ids)) AND r.successor_stream IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence)
            WHERE e.thread_id=r.thread_id AND e.operation='lead_set' AND l.lead_stream_id=r.successor_stream)""",
        dict(ids=json.dumps(thread_ids)))]


def lead_thread_of(conn, stream_id):
    # A seat is reserved across generation changes until its lead ends.
    found = None
    for row in conn.execute(_RETAINED):
        if _binding(row)["stream_id"] == stream_id:
            found = row["thread_id"]
    return found


def last_led(conn, stream_id, generation=None):
    """The thread that this agent, or only this run of it, was given last, also when it leads nothing any more."""
    row = conn.execute("""SELECT e.thread_id FROM v2_thread_lead_events l JOIN v2_thread_events e USING(sequence)
        WHERE e.operation='lead_set' AND l.lead_stream_id=:stream AND (:run IS NULL OR l.lead_generation=:run)
        ORDER BY e.sequence DESC LIMIT 1""", dict(stream=stream_id, run=generation)).fetchone()
    return row and row[0]


def taking_over(conn, stream_id, generation=None):
    """The thread whose change of agent started this one. It reads the thread before it leads it, or never does."""
    row = conn.execute("""SELECT thread_id FROM v2_thread_replacements WHERE state<>'complete' AND (
        (successor_stream=:stream AND (:run IS NULL OR successor_generation=:run))
        OR spawn_key IN (SELECT idempotency_key FROM v2_handoff_successors WHERE host || ':' || session_name=:stream
                         AND (:run IS NULL OR successor_generation=:run)))
        ORDER BY rowid DESC LIMIT 1""", dict(stream=stream_id, run=generation)).fetchone()
    return row and row[0]


def _seat_open(seat, generation):
    return (seat is not None and seat["status"] == "open" and seat["closed_at"] is None
            and generation is not None and seat["session_generation"] == generation)


def seat_active(conn, stream_id, generation):
    return (_seat_open(_seat_conn(conn, stream_id), generation)
            and authority_state(conn, stream_id, generation) is None)


def may_act(conn, stream_id, generation):
    """An agent that is stopped keeps its place until the desk decides, but it reads and answers nothing."""
    return seat_active(conn, stream_id, generation) and agent_stop.current(conn, stream_id) is None


def gone(conn, lead):
    """Whether nobody can write as this lead any more: there is none, its run has ended or died, or it is stopped.

    One that is closing, moving, out of reach or without allowance may still come back and write."""
    seat = _seat_conn(conn, lead["stream_id"]) if lead else None
    return (not lead or not _seat_open(seat, lead["generation"]) or seat["pane_status"] == "pane_dead"
            or bool(seat.get("presumed_dead_at")) or agent_stop.current(conn, lead["stream_id"]) is not None)


def may_take_thread(conn, stream_id, generation):
    """Whoever sets a lead asks this in the same transaction. A run that is on its way out takes no thread.

    Its handoff counts from the claim of the successor until it has ended without closing this run. An owed
    close of an archived thread does not count: that close keeps an agent which has other work by then."""
    import handoff
    from sessions import closing_seats
    from store import SELF_CLOSE_INTENT_PREFIX

    if stream_id in closing_seats or conn.execute("SELECT 1 FROM kv WHERE k=?", (
            SELF_CLOSE_INTENT_PREFIX + json.dumps([stream_id, generation]),)).fetchone():
        return False
    claim = conn.execute("""SELECT o.state,o.delivery_receipt,s.status FROM v2_handoff_successors h
        LEFT JOIN v2_spawn_outcomes o USING(host,session_name) LEFT JOIN sessions s USING(host,session_name)
        WHERE h.source_stream_id=? AND h.source_generation=?""", (stream_id, generation)).fetchone()
    if not claim:
        return True
    receipt = json.loads(claim["delivery_receipt"] or "{}").get("handoff")
    if receipt:
        return not handoff.unfinished(receipt)
    return claim["state"] in ("failed", "cancelled") and claim["status"] != "open"


def require_may_take_thread(conn, stream_id, generation):
    if not may_take_thread(conn, stream_id, generation):
        raise ThreadLeadError("thread_lead_being_replaced", "This agent is being replaced or closed. "
                              "Choose the agent that takes over, or another one.")


def blocked(conn, thread_id):
    """Whether a refusal on this thread, or of the agent that leads it or led it last, still waits to be cleared."""
    try:
        if agent_stop.unruled(conn, thread_id):
            return True
    except agent_stop.ThreadNotRead:
        agent_stop.log.warning("Cannot verify refusal status for thread %s", thread_id, exc_info=True)
        return True
    lead = retained_lead(conn, thread_id) or last_lead(conn, thread_id)
    stop = lead and agent_stop.current(conn, lead["stream_id"])
    return bool(stop and stop["stop_cause"] == agent_stop.REFUSAL
                and not agent_stop.refusals(conn)[stop["episode_id"]]["cleared_at"])


def require_ruled(conn, *thread_ids):
    for thread_id in filter(None, thread_ids):
        if blocked(conn, thread_id):
            raise ThreadLeadError(agent_stop.UNRULED, "An agent in this thread was stopped because its AI provider "
                                  "refused the work. Your assistant has to clear it first, see agent-orch agent-stop list.")


def qualifies(conn, thread_id):
    lead = current_lead(conn, thread_id)
    return lead is not None and lead_may_read(conn, lead["stream_id"], lead["generation"], thread_id)


def qualified_leads(conn, stream):
    """Every current lead that `qualifies` accepts, read together for a list.

    Only a work lane and a seat that a host transfer names need their own check."""
    seats = {row["stream_id"]: row for row in conn.execute("""SELECT s.host || ':' || s.session_name AS stream_id,
        s.status,s.closed_at,g.generation AS session_generation FROM sessions s
        LEFT JOIN v2_session_generations g USING(host,session_name) WHERE s.status='open'""")}
    lanes = {row["accountable_thread_id"]: row for row in store_work_lanes.open_accountable_lanes_conn(conn)}
    moved = transferred_seats(conn)
    stopped = {row[0] for row in conn.execute(
        "SELECT stream_id FROM v2_routing_integrity WHERE stop_cause IS NOT NULL AND lifted_at IS NULL")}
    result = {}
    for row in conn.execute(_CURRENT + " AND t.stream_id=?", (stream,)).fetchall():
        try:
            lead = _binding(row)
        except ThreadLeadError:
            continue
        sid, generation = lead["stream_id"], lead["generation"]
        if lane := lanes.get(row["thread_id"]):
            accepted = store_work_lanes.lane_executor_conn(conn, lane) == lead
        else:
            accepted = _seat_open(seats.get(sid), generation) and (
                sid not in moved or authority_state(conn, sid, generation) is None)
        if accepted and sid not in stopped:
            result[row["thread_id"]] = lead
    return result


def lead_may_read(conn, actor, generation, thread_id):
    from thread_replace import barred
    if barred(conn, actor, generation):
        return False
    expected = {"stream_id": actor, "generation": generation}
    if (lane := store_work_lanes.open_accountable_lane_conn(conn, thread_id)) is not None:
        return store_work_lanes.lane_executor_conn(conn, lane) == expected and may_act(conn, actor, generation)
    return current_lead(conn, thread_id) == expected and may_act(conn, actor, generation)


def handoff_in_flight(conn, stream_id, generation):
    proof = conn.execute("""SELECT predecessor_stream_id, predecessor_generation
        FROM v2_assistant_direct_handoff_proofs
        WHERE successor_stream_id=? AND successor_generation=?""", (stream_id, generation)).fetchone()
    return proof is not None and seat_active(conn, *proof)


def _write(conn, thread_id, operation, stream_id, generation, previous, actor, actor_generation):
    sequence = conn.execute("""INSERT INTO v2_thread_events
        (thread_id,operation,actor,actor_generation,created_at) VALUES (?,?,?,?,?)""",
        (thread_id, operation, actor, actor_generation, tags.timestamp())).lastrowid
    conn.execute("""INSERT INTO v2_thread_lead_events
        (sequence,lead_stream_id,lead_generation,previous_stream_id,previous_generation)
        VALUES (?,?,?,?,?)""", (sequence, stream_id, generation,
                              previous and previous["stream_id"], previous and previous["generation"]))
    tags.ensure_entry(conn, tags.resolve(conn, "thread_event", str(sequence)))
    return sequence


def write_lead_set(conn, thread_id, stream_id, generation, previous, actor, actor_generation, *, handoff=False):
    from store_work_lanes import sync_accountable_staffing_conn, validate_accountable_staffing_conn

    require_ruled(conn, thread_id)
    require_may_take_thread(conn, stream_id, generation)
    validate_accountable_staffing_conn(conn, thread_id, stream_id, generation)
    sequence = _write(conn, thread_id, "lead_set", stream_id, generation, previous, actor, actor_generation)
    # Restoring even the same lead must not collect inputs sent while it was detached.
    if conn.execute("""SELECT 1 FROM v2_thread_filing_state
            WHERE source='desk_chat_started' AND subject_stream=? AND subject_id=?""",
            (stream_id, thread_id)).fetchone():
        conn.execute("""UPDATE v2_thread_filing_state SET position=?
            WHERE source='desk_chat_started' AND subject_stream=? AND subject_id=?""",
            (tags.send_receipt_high_water(conn), stream_id, thread_id))
    sync_accountable_staffing_conn(conn, thread_id, sequence, actor, actor_generation, handoff=handoff)
    from thread_home_route import follow_lead
    follow_lead(conn, thread_id, stream_id, generation)
    return sequence


def write_lead_return(conn, thread_id, lead, actor, actor_generation):
    """The record that a change of agent starts from. This agent is gone and gets nothing, so it needs no right to lead.

    It names itself as the one before, which no other record does, so a timeline shows only the change that follows."""
    from store_work_lanes import sync_accountable_staffing_conn

    sequence = _write(conn, thread_id, "lead_set", lead["stream_id"], lead["generation"], lead, actor, actor_generation)
    sync_accountable_staffing_conn(conn, thread_id, sequence, actor, actor_generation)


def write_lead_clear(conn, thread_id, previous, actor, actor_generation):
    from store_work_lanes import sync_accountable_staffing_conn

    sequence = _write(conn, thread_id, "lead_cleared", None, None, previous, actor, actor_generation)
    sync_accountable_staffing_conn(conn, thread_id, sequence, actor, actor_generation)
    return sequence


def follow_seat(conn, from_sid, from_gen, to_sid, to_gen):
    thread_id = lead_thread_of(conn, from_sid)
    if thread_id is None:
        return None
    previous = retained_lead(conn, thread_id)
    if previous["generation"] != from_gen:
        return None
    from thread_direct import audience, membership
    if audience(conn, thread_id) or membership(conn, to_sid):
        # Native transfers cannot grant access to a direct conversation.
        raise ThreadLeadError("thread_direct_recovery_required")
    return write_lead_set(conn, thread_id, to_sid, to_gen, previous, "daemon", None, handoff=True)
