"""Decide a lead copy once, in the transaction that first tags its operator input."""

from contextlib import contextmanager
from hashlib import sha256
import json

from send_metadata import message_reference, summary_request_block
from store_routing import _member_finalized_conn, _ORDINARY_INPUT
import thread_delivery_resolver as resolver
import thread_leads as leads
import thread_registry
import thread_reply_duty as duty
import thread_subscription as subscriptions
import thread_tags as tags

PREFIX = "thread-lead:"


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_lead_deliveries (
        sequence INTEGER PRIMARY KEY,
        stream_id TEXT NOT NULL, message_id TEXT NOT NULL, thread_id TEXT NOT NULL,
        decided_at TEXT NOT NULL, lead_stream_id TEXT, lead_generation TEXT,
        notice_id TEXT UNIQUE, reason TEXT, duty TEXT, duty_reason TEXT,
        UNIQUE(stream_id,message_id),
        CHECK((notice_id IS NULL) = (reason IS NOT NULL)),
        CHECK((notice_id IS NULL) = (lead_stream_id IS NULL)),
        CHECK((notice_id IS NULL) = (lead_generation IS NULL)))""")
    # Pre-delegation decisions stay historical and confer no right to reply.
    columns = {r[1] for r in conn.execute("PRAGMA table_info(v2_thread_lead_deliveries)")}
    for name in ("duty", "duty_reason"):
        if name not in columns:
            conn.execute(f"ALTER TABLE v2_thread_lead_deliveries ADD COLUMN {name} TEXT")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_lead_deliveries_thread
        ON v2_thread_lead_deliveries(thread_id,sequence)""")


@contextmanager
def first_tags(conn, stream_id, *, classified=False, store=None):
    """Bracket the entire filing, including all replies in a recovery.

    Episodes are append-only except for retirement. Under the writer lock the
    last id freezes all prior history, including retired and 'none' episodes.
    """
    if tags.setting(conn, tags.LEAD_MODE) == "off":
        yield
        return
    before = conn.execute("SELECT coalesce(max(id),0) FROM v2_thread_tags").fetchone()[0]
    yield
    # Scan only the newly appended range. Probe the indexed subject history
    # for each candidate, irrespective of the kind of its earlier tags.
    first = conn.execute("""SELECT subject_id,min(target_id),count(*) FROM v2_thread_tags t NOT INDEXED
        WHERE t.id>? AND t.subject_kind='operator_message' AND t.subject_stream=?
          AND t.target_kind='thread' AND t.retired_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM v2_thread_tags old WHERE old.subject_kind=t.subject_kind
              AND old.subject_stream=t.subject_stream AND old.subject_id=t.subject_id AND old.id<=?)
        GROUP BY subject_id ORDER BY min(t.id)""", (before, stream_id, before))
    for message_id, thread_id, count in first.fetchall():
        if count == 1:
            admit(conn, stream_id, message_id, thread_id, tags.timestamp(), classified=classified, store=store)
        elif classified and tags.setting(conn, tags.LEAD_MODE) == "on":
            current = tags.live_tags(conn, ("operator_message", stream_id, message_id))
            inform_leads(conn, stream_id, message_id, [identity for kind, identity in current if kind == "thread"])


def inform_leads(conn, stream, message, threads):
    """Multiple ordinary tags share the information-copy outbox. Only the desk may reply."""
    import thread_home_route

    route = thread_home_route._route(conn, stream, message)
    if not route or _member_finalized_conn(conn, stream, message):
        return
    now = tags.timestamp()
    for identity in threads:
        lead, _ = thread_home_route._eligible(conn, stream, identity)
        if lead:
            seat = lead["stream_id"], lead["generation"]
            decisions = _resolve(conn, ("operator_message", stream, message), identity, seat)
            if decisions and all(row.timing == "immediate" for row in decisions):
                thread_home_route._copy(conn, route, identity, lead, now, holds=False)


def copy_text(route, thread, who, summary_block="", *, marked=False, post_key=None):
    count = len(json.loads(route["attachments_json"]))
    ending = f"{duty.assistant_title()} answers this message."
    if post_key:
        ending = (f"Answer only your part in this thread with agent-orch thread-ledger thread post "
                  f"{thread['thread_id']} --key {post_key} --message <answer>. "
                  "The planner covers the separate idea. Do not reply to the original message.")
    elif who == "lead":
        start = duty.landed_at(json.loads(route["route_json"]))
        ending = duty.instruction_text(duty.instructions(route["input_identity"], start, marked=marked))
    sender = json.loads(route["route_json"] or "{}").get("home_sender")
    label = f"From {sender} · " if sender else ""
    return (f"Thread {thread['thread_id']} · {thread['title']}\n"
            f"{label}Operator message {route['input_identity']} sent {route['created_at']} · "
            f"{count} attachment{'' if count == 1 else 's'}\n"
            f"{route['body']}\n{ending}{summary_block}")


def _resolve(conn, subject, thread_id, lead):
    position = conn.execute(f"SELECT rowid FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject).fetchone()[0]
    event = resolver.Event(subject, "operator_message", "", {"thread": thread_id}, "operator", position)
    rules = conn.execute("SELECT * FROM v2_thread_subscriptions WHERE role='thread_lead'")
    return resolver.resolve(event, rules, desk=None, owner=None, led=False, parent=None, thread_lead=lead)


def admit(conn, stream_id, message_id, thread_id, now, *, classified=False, store=None):
    def record(reason, seat=(None, None), notice=None, assignment=(None, None)):
        conn.execute("""INSERT INTO v2_thread_lead_deliveries
            (stream_id,message_id,thread_id,decided_at,lead_stream_id,lead_generation,notice_id,reason,duty,duty_reason)
            VALUES (?,?,?,?,?,?,?,?,?,?)""", (stream_id, message_id, thread_id, now, *seat, notice, reason, *assignment))

    route = conn.execute(f"""SELECT r.* FROM {tags.ROUTE_TABLE} r
        WHERE r.stream_id=? AND r.input_identity=? AND {_ORDINARY_INPUT}""", (stream_id, message_id)).fetchone()
    if not route:
        return record("not_ordinary")
    thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream_id, thread_id)).fetchone()
    if not thread:
        return record("thread_unregistered")
    if thread["state"] != "open":
        return record("thread_not_open")
    lead = leads.current_lead(conn, thread_id)
    if lead is None:
        return record("no_lead")
    # A native final must only answer its own private turn. Desk follow-ups
    # retain their single tagged publication without inserting another input.
    from thread_direct import audience
    if audience(conn, thread_id):
        return record("private_lead")
    if not leads.lead_may_read(conn, lead["stream_id"], lead["generation"], thread_id):
        return record("lead_not_live")
    if _member_finalized_conn(conn, stream_id, message_id):
        return record("already_answered")
    subject = ("operator_message", stream_id, message_id)
    seat = lead["stream_id"], lead["generation"]
    decisions = _resolve(conn, subject, thread_id, seat)
    if not decisions:
        return record("no_row")
    # A deferred or suppressed copy cannot carry an immediate reply obligation.
    if any(row.timing != "immediate" for row in decisions):
        return record("unsupported_timing")
    if tags.setting(conn, tags.LEAD_MODE) != "on":
        return record("observe_only")

    notice = PREFIX + sha256(json.dumps([stream_id, message_id]).encode()).hexdigest()
    assignment = duty.admission(conn, route, classified=classified, store=store)
    record(None, seat, notice, assignment)
    if assignment[0] == "lead":
        duty.project_turn(conn, route)
    from message_summaries import rule
    block = summary_request_block(route["body"], message_reference(stream_id, message_id), rule(conn, stream_id))
    subscriptions.notify(conn, notice, subject, seat, copy_text(route, thread, assignment[0], block),
                         kind="thread_delivery", event=("operator_message", ""), path="thread_lead")


def latest(conn, stream_id, thread_id):
    decision = conn.execute("""SELECT * FROM v2_thread_lead_deliveries
        WHERE thread_id=? AND stream_id=? ORDER BY sequence DESC LIMIT 1""", (thread_id, stream_id)).fetchone()
    if not decision:
        return None
    result = {key: decision[key] for key in decision.keys()
              if key not in ("duty", "duty_reason") or decision[key] is not None}
    if decision["notice_id"]:
        row = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (decision["notice_id"],)).fetchone()
        metadata = json.loads(row["metadata"])
        copy = {"stream_id": row["recipient_stream_id"], "generation": metadata["root_generation"]}
        if row["delivered_at"]:
            copy["state"] = "landed"
        elif row["terminal_at"]:
            reason = row["terminal_reason"]
            if reason.startswith("unproved_after_deadline"):
                copy["state"] = "unproved"
            else:
                copy.update(state="failed", reason=metadata.get("terminal_transport_code") or reason)
        elif row["last_error"] == "submission_proof_pending":
            copy["state"] = "proof_pending"
        else:
            copy["state"] = "queued"
        result["copy"] = copy
    return result


def describe(decision):
    text = f"Delivery {decision['message_id']} at {decision['decided_at']}"
    if decision["reason"]:
        return f"{text} {decision['reason']}"
    if decision.get("duty"):
        text += f" duty {decision['duty']}"
        if decision.get("duty_reason"):
            text += f" ({decision['duty_reason']})"
    copy = decision["copy"]
    return (f"{text} admitted to {decision['lead_stream_id']} @ {decision['lead_generation']}\n"
            f"Copy {decision['notice_id']} {copy['state']} {copy['stream_id']} @ {copy['generation']}"
            + (f" {copy['reason']}" if "reason" in copy else ""))


def may_move(conn, notice, metadata, generation, target, target_generation):
    """Check the binding in the custody write, after the lead has followed.

    Handoff already excludes attempts and stale generations. Transfer refuses
    unresolved attempts but normally rewrites even a stale notice's address.
    Never let a stale copy acquire a matching fence on a different seat.
    """
    identity = notice["notice_id"]
    if notice["kind"] == "thread_delivery":
        if not isinstance(metadata, dict) or metadata.get("delivery_path") == "operator_attachment":
            return False
        from thread_work_notice import owns
        if owns(identity):
            # The assignment event, including its original recipient, is immutable.
            # A successor gets its own reference after proof reconciliation.
            return False
    if notice["kind"] != "thread_delivery" or not identity.startswith(PREFIX):
        return True
    if metadata.get("root_generation") != generation:
        # Preserve the ordinary host transfer path and its stale send fence,
        # except if rewriting the address alone would revive this old copy.
        if metadata.get("root_generation") != target_generation:
            return True
        reason = "unknown_session"
    else:
        row = conn.execute("SELECT thread_id FROM v2_thread_lead_deliveries WHERE notice_id=?",
                           (identity,)).fetchone()
        from thread_home_route import copy_of, follow_copy
        copy = copy_of(conn, identity)
        row = row or copy and (copy["thread_id"],)
        lead = {"stream_id": target, "generation": target_generation}
        if row and leads.current_lead(conn, row[0]) == lead:
            if not copy:
                return True
            # Every Home copy names its seat and host, so the next seat gets its own.
            follow_copy(conn, copy, lead)
            return False
        reason = "lead_did_not_follow"
    conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=?,last_error=?
        WHERE notice_id=? AND delivered_at IS NULL AND terminal_at IS NULL""",
        (tags.timestamp(), reason, reason, identity))
    return False
