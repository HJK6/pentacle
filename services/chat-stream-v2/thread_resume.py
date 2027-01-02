"""Reconnect a retained lead after a verified native resume. Never infer continuity from a name."""
import json
import logging

from store_assistant_binding import _seat_conn
from store_work_lanes import open_accountable_lane_conn
import agent_stop
import thread_direct
import thread_home
import thread_leads
import thread_registry
import thread_replace
import thread_tags as tags

ACTOR = "thread-resume"
log = logging.getLogger(__name__)


def predecessors(conn, tid, stream, sequence, original, current, *, through=None):
    """Only uninterrupted service resume events extend an opening or desk decision."""
    previous = []
    if original == current:
        return previous if through is None or through == sequence else None
    for event in conn.execute(f"""SELECT b.sequence,b.operation,b.actor,b.actor_generation,l.*
            FROM v2_thread_events b LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
            LEFT JOIN v2_thread_lead_events l USING(sequence)
            WHERE b.thread_id=? AND b.sequence>? AND {thread_leads.BINDING_DECISION}
            ORDER BY b.sequence""", (tid, sequence)):
        if (event["operation"] != "lead_set" or event["actor"] != ACTOR or event["actor_generation"] is not None
                or event["previous_stream_id"] != stream or event["lead_stream_id"] != stream
                or event["previous_generation"] != original or not event["lead_generation"]):
            return None
        previous.append(original)
        original = event["lead_generation"]
        if original == current:
            return previous if through is None or through == event["sequence"] else None
    return None


def continues(conn, tid, stream, sequence, original, current, *, through=None):
    return predecessors(conn, tid, stream, sequence, original, current, through=through) is not None


def _verified(conn, stream, old, new, receipt):
    seat = _seat_conn(conn, stream)
    if (not seat or seat["provider"] not in {"claude", "codex"} or seat["pane_status"] != "pane_alive"
            or seat["offline_since_ts"] or seat["presumed_dead_at"]):
        return False
    try:
        proof = json.loads(receipt or "null")
        if not isinstance(proof, dict) or proof.get("resume_generation") != new:
            return False
        if "resume_previous_generation" in proof:
            if proof["resume_previous_generation"] != old:
                return False
        elif seat["provider"] != "codex":
            return False
    except (TypeError, ValueError):
        return False
    return same_session(conn, stream, [old, new], seat=seat)


def same_session(conn, stream, generations, *, seat=None):
    """Verify consecutive history, including any identity learned after a resume."""
    if seat is None:
        seat = _seat_conn(conn, stream)
    if (not seat or seat["provider"] not in {"claude", "codex"} or len(generations) < 2
            or seat["session_generation"] != generations[-1]):
        return False
    new = generations[-1]
    try:
        # Older Codex receipts name only the new generation. The observer must
        # belong to it. No retained identity may contradict the current transcript.
        if seat["provider"] == "codex":
            observer = json.loads(seat["observer_binding"] or "null")
            if (not isinstance(observer, dict) or observer.get("generation") != new
                    or not isinstance(observer.get("transcript"), dict)):
                return False
            transcript = observer["transcript"]
            native = transcript.get("session_id")
            if transcript.get("native_session_id") not in (None, native):
                return False
        else:
            native = seat["claude_session_id"]
        if not isinstance(native, str) or not native.strip():
            return False
    except (TypeError, ValueError):
        return False
    rows = conn.execute("""SELECT generation,provider,created_at,closed_at,native_session_id
        FROM v2_session_generation_history WHERE host=? AND session_name=?
        ORDER BY rowid DESC LIMIT ?""", (*stream.split(":", 1), len(generations))).fetchall()
    rows.reverse()
    return ([r["generation"] for r in rows] == generations and rows[-1]["closed_at"] is None
            and all(r["provider"] == seat["provider"] and r["native_session_id"] in (None, native)
                    for r in rows)
            and all(a["closed_at"] and a["created_at"] <= a["closed_at"] <= b["created_at"]
                    for a, b in zip(rows, rows[1:])))


def _refused(conn, tid, stream, generation):
    """A refused run never gets its thread back, and nobody does before the ruling. `_verified` has proved the seat.

    What cannot be read gives nothing back, so one damaged record never stops the pass for the other threads."""
    try:
        return (agent_stop.refused_run(conn, agent_stop.native_of(_seat_conn(conn, stream)), stream, generation) is not None
                or thread_leads.blocked(conn, tid))
    except ValueError:
        log.warning("subsystem=thread_filing action=refusal_not_read thread=%s", tid, exc_info=True)
        return True


def reconcile(conn, parent, after, end, *, probe):
    """Check the same bounded page on the reader and again under the filing write lock."""
    import thread_chat

    for seq, tid, sid, old, new, receipt in conn.execute("""SELECT l.sequence,t.thread_id,
            l.lead_stream_id,l.lead_generation,g.generation,o.delivery_receipt
        FROM v2_thread_lead_events l JOIN v2_thread_events e USING(sequence)
        JOIN v2_threads t USING(thread_id)
        JOIN v2_session_generations g ON g.host=substr(l.lead_stream_id,1,instr(l.lead_stream_id,':')-1)
            AND g.session_name=substr(l.lead_stream_id,instr(l.lead_stream_id,':')+1)
        JOIN v2_spawn_outcomes o USING(host,session_name)
        WHERE l.sequence>? AND l.sequence<=? AND t.stream_id=? AND e.operation='lead_set'
          AND l.lead_generation<>g.generation AND o.state='delivered' ORDER BY l.sequence""",
            (after, end, parent)):
        prior = dict(stream_id=sid, generation=old)
        if (not _verified(conn, sid, old, new, receipt)
                or _refused(conn, tid, sid, old)
                or not thread_chat.visible_seat(conn, parent, dict(stream_id=sid, generation=new))
                or thread_direct.audience(conn, tid) is not None or open_accountable_lane_conn(conn, tid)
                or thread_replace.pending(conn, tid) or not thread_leads.may_take_thread(conn, sid, new) or thread_home.protected(conn, tid) or thread_registry.canonical_thread_id(conn, tid) != tid
                or thread_leads.current_assignment(conn, tid) != dict(prior, assignment_sequence=seq)
                or conn.execute("SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=?", (tid,)).fetchone()
                or conn.execute("SELECT 1 FROM v2_thread_chats WHERE stream_id=? AND generation=?",
                                (sid, new)).fetchone()):
            continue
        chat = conn.execute(f"""SELECT * FROM {thread_chat.SERVED} WHERE thread_id=? AND stream_id=?
            AND generation=? AND ceiling IS NULL""", (tid, sid, old)).fetchone()
        if probe:
            return seq
        if chat:
            # Close the previous receipt interval before write_lead_set advances the desk floor.
            ceiling = tags.send_receipt_high_water(conn)
            conn.execute("""INSERT INTO v2_thread_former_chats VALUES (?,?,?,?,?,?)""",
                         (tid, chat["spawn_key"], sid, old, chat["floor"], ceiling))
            conn.execute("""UPDATE v2_thread_chats SET generation=? WHERE thread_id=?""", (new, tid))
            conn.execute("""UPDATE v2_thread_filing_state SET position=?
                WHERE source='plus_started' AND subject_stream=? AND subject_id=?""", (ceiling, sid, tid))
        thread_leads.write_lead_set(conn, tid, sid, new, prior, ACTOR, None, handoff=True)
        log.info("subsystem=thread_filing bug_ref=thread_lead_after_resume action=resumed assignment=%s", seq)
        return seq
