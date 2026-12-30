"""Reply custody. The assistant reads the immutable admission minus its one possible return."""

from datetime import datetime, timezone
import json
import os
import shlex
import time

RETURN_KIND = "thread_lead_return"
UNANSWERED_AFTER_SECONDS = 300
INSTRUCTION = "You answer this message. Acknowledge or answer within 60 seconds of receiving it."


def initialize(conn):
    import thread_work_notice
    thread_work_notice.initialize(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_lead_returns (
        stream_id TEXT NOT NULL, message_id TEXT NOT NULL, thread_id TEXT NOT NULL,
        returned_at TEXT NOT NULL, reason TEXT NOT NULL, acknowledged INTEGER NOT NULL,
        PRIMARY KEY(stream_id,message_id))""")


def landed_at(payload):
    timings = payload.get("timings") or {}
    if not isinstance(timings, dict):
        return None
    stamp = timings.get("landed_at") or timings.get("delivery_recorded_at")
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


def timestamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def admission(conn, route, *, classified, store, marked=False, opening=False):
    """Called for admitted copies only, before either the copy or decision is written.

    A mark names its lead at any time, so the landing age does not apply to it."""
    import thread_tags as tags

    publication = tags.setting(conn, tags.LEAD_PUBLISH_MODE)
    if publication != "reply" and not (opening and publication == "post"):
        return "assistant", "mode"
    if not classified:
        return "assistant", "not_classified"
    if (tags.setting(conn, tags.ENFORCE) != "on"
            or not store._strict_publication_state_conn(conn, route["stream_id"])["enabled"]):
        return "assistant", "not_enforced"
    dispatch = route["dispatch_id"]
    if conn.execute("""SELECT 1 FROM v2_assistant_composite_publications WHERE stream_id=? AND dispatch_id=?
                       UNION ALL SELECT 1 FROM v2_outbound_notices WHERE notice_id=? LIMIT 1""",
                    (route["stream_id"], dispatch, "dispatch_no_reply:" + dispatch)).fetchone():
        return "assistant", "already_handled"
    start = landed_at(json.loads(route["route_json"]))
    if not marked and (start is None or time.time() - start >= 120):
        return "assistant", "late"
    return "lead", None


def assistant_title():
    """Use the primary composite's configured display name for operator-facing instructions."""
    return os.environ.get("PENTACLE_ASSISTANT_COMPOSITE_TITLE", "").strip()[:120] or "The assistant"


def instructions(message, start, acknowledged=False, marked=False):
    command = shlex.join(["agent-orch", "thread-ledger", "thread", "reply", message])
    result = {"instruction": INSTRUCTION,
              "ack_command": command + ' --ack --message "<text>"',
              "final_command": command + ' --final --message "<text>"'}
    if marked:
        result["return_command"] = command + ' --return --reason "<text>"'
    elif not acknowledged:
        result["return_at"] = timestamp(start + UNANSWERED_AFTER_SECONDS)
    return result


def instruction_text(item):
    lines = [item["instruction"], "To cover a set, run agent-orch thread-ledger thread pending-replies "
             "THREAD_ID and add --reply-set DIGEST to the reply."]
    if "return_at" in item:
        lines.append(f"{assistant_title()} takes over at {item['return_at']} if you have not replied.")
    lines += [item["ack_command"], item["final_command"]]
    if "return_command" in item:
        lines += ["If this message is not for you, hand it back.", item["return_command"]]
    return "\n".join(lines)


def _installed(conn):
    # These tables are installed together. Ordinary routing also runs before
    # ledger initialization, and after an initialization failure.
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE name='v2_thread_lead_returns'").fetchone()


def returned(conn, stream, message):
    return _installed(conn) and conn.execute(
        "SELECT * FROM v2_thread_lead_returns WHERE stream_id=? AND message_id=?", (stream, message)).fetchone()


HELD = """d.duty='lead' AND NOT EXISTS (SELECT 1 FROM v2_thread_lead_returns b
           WHERE b.stream_id=d.stream_id AND b.message_id=d.message_id)"""


# A returned sibling needs the desk to finish just that part. Its other
# destination keeps the separate result hold and its original parent.
HOME_HELD = """(m.state='forwarding' OR (m.state='result_open'
    AND json_extract(m.handover_json,'$.parts[0].service_result')=1
    AND NOT EXISTS (SELECT 1 FROM v2_thread_lead_returns b
        WHERE b.stream_id=m.stream_id AND b.message_id=m.message_id)))"""


def held(conn, stream, message):
    if _installed(conn):
        row = conn.execute(f"""SELECT d.* FROM v2_thread_lead_deliveries d
            WHERE d.stream_id=? AND d.message_id=? AND {HELD}""", (stream, message)).fetchone()
        if row:
            return row
        return conn.execute(f"""SELECT NULL AS lead_stream_id,NULL AS lead_generation,NULL AS thread_id
            FROM v2_home_route_marks m WHERE m.stream_id=? AND m.message_id=? AND {HOME_HELD}""",
            (stream, message)).fetchone()


def exclude_held(conn):
    """Predicate for routing queries with a route aliased to r."""
    if not _installed(conn):
        return ""
    return f""" AND NOT EXISTS (SELECT 1 FROM v2_thread_lead_deliveries d
        WHERE d.stream_id=r.stream_id AND d.message_id=r.input_identity AND {HELD})
        AND NOT EXISTS (SELECT 1 FROM v2_home_route_marks m WHERE m.stream_id=r.stream_id
            AND m.message_id=r.input_identity AND {HOME_HELD}) """


def check_publish(conn, stream, dispatch, members):
    if not (dispatch or members) or not _installed(conn):
        return
    row = conn.execute(f"""SELECT d.thread_id FROM v2_thread_lead_deliveries d
        WHERE d.stream_id=? AND d.message_id IN (
          SELECT input_identity FROM v2_assistant_composite_routes WHERE stream_id=? AND dispatch_id=?
          UNION ALL SELECT value FROM json_each(?)) AND {HELD} LIMIT 1""",
        (stream, stream, dispatch, json.dumps(members or []))).fetchone()
    if row:
        raise ValueError("thread_lead_holds_reply: " + row[0])
    if conn.execute(f"""SELECT 1 FROM v2_home_route_marks m WHERE m.stream_id=? AND {HOME_HELD}
            AND m.message_id IN (SELECT input_identity FROM v2_assistant_composite_routes
                WHERE stream_id=? AND dispatch_id=? UNION ALL SELECT value FROM json_each(?))""",
            (stream, stream, dispatch, json.dumps(members or []))).fetchone():
        raise ValueError("thread_lead_holds_reply")


def project_turn(conn, route):
    """Reflect the immutable records in the route already read by the turn mirror."""
    state = "held" if held(conn, route["stream_id"], route["input_identity"]) else "returned"
    conn.execute("""UPDATE v2_assistant_composite_routes
        SET route_json=json_set(route_json,'$.turn_reply',?) WHERE route_id=?""",
        (state, route["route_id"]))


def delegated(conn, stream, members):
    if not _installed(conn):
        return []
    rows = conn.execute(f"""SELECT d.message_id,d.thread_id,d.lead_stream_id,d.lead_generation
        FROM v2_thread_lead_deliveries d WHERE d.stream_id=?
        AND d.message_id IN (SELECT value FROM json_each(?)) AND {HELD} ORDER BY d.message_id""",
        (stream, json.dumps(members)))
    result = [{"message_id": row["message_id"], "thread_id": row["thread_id"],
               "lead": {"stream_id": row["lead_stream_id"], "generation": row["lead_generation"]}}
              for row in rows]
    for key, data in conn.execute("""SELECT message_id,handover_json FROM v2_home_route_marks
            WHERE stream_id=? AND state='forwarding' AND message_id IN (SELECT value FROM json_each(?))""",
            (stream, json.dumps(members))):
        for part in json.loads(data)["parts"]:
            binding = part["binding"]
            result.append(dict(message_id=key, thread_id=part["thread_id"],
                               lead=binding and {k: binding[k] for k in ("stream_id", "generation")}))
    return result


def matches(targets, thread_id):
    return [value for kind, value in targets if kind == "thread"] == [thread_id]


def selects(conn, stream, message, thread_id):
    """Whether the message still belongs to this thread, by its mark or by its only thread tag."""
    import thread_home_route
    import thread_tags as tags

    if thread_home_route.saved(conn, stream, message):
        return thread_id in thread_home_route.ids_of(conn, stream, message)
    return matches(tags.live_tags(conn, ("operator_message", stream, message)), thread_id)


def open_inputs():
    from store_routing import pending_input
    return f"""FROM v2_thread_lead_deliveries d JOIN v2_assistant_composite_routes r
            ON r.stream_id=d.stream_id AND r.input_identity=d.message_id
         WHERE d.stream_id=? AND r.delivery_state='landed' AND {pending_input()}"""


def show(conn, stream, thread_id):
    from store_routing import _member_answered_conn
    from thread_home_route import marked

    now = time.time()
    current, previous, lines = [], [], []
    rows = conn.execute(f"""SELECT d.message_id,r.route_json {open_inputs()}
        AND d.thread_id=? AND d.duty='lead' ORDER BY r.created_at,r.rowid""", (stream, thread_id))
    for row in rows:
        message = row["message_id"]
        back = returned(conn, stream, message)
        if back:
            previous.append({"message_id": message, "returned_at": back["returned_at"],
                             "reason": back["reason"], "acknowledged": bool(back["acknowledged"])})
            lines.append(f"Returned {message} at {back['returned_at']} ({back['reason']}, "
                         f"acknowledged={bool(back['acknowledged'])})")
        else:
            start = landed_at(json.loads(row["route_json"]))
            ack = _member_answered_conn(conn, stream, message)
            item = dict(message_id=message, age_s=max(0, int(now - start)), acknowledged=ack,
                        **instructions(message, start, ack, marked(conn, stream, message)))
            current.append(item)
            lines.append(f"Held {message}, age {item['age_s']}s, acknowledged={ack}\n" + instruction_text(item))
    return {"held": current, "returned": previous}, lines


def _reason(conn, store, route, thread, acknowledged, now):
    import thread_home_route
    import thread_leads
    import thread_tags as tags

    stream = route["stream_id"]
    if tags.setting(conn, tags.LEAD_PUBLISH_MODE) != "reply":
        return "mode_off"
    if not store._strict_publication_state_conn(conn, stream)["enabled"]:
        return "strict_off"
    mark = thread_home_route.saved(conn, stream, route["input_identity"])
    marked = bool(mark and mark["admitted_at"])
    if marked and not thread_home_route.admits(thread_home_route.mode(conn), mark["set_by"]):
        return "route_off"
    if not selects(conn, stream, route["input_identity"], thread["thread_id"]):
        return "retagged"
    if thread["state"] != "open":
        return "thread_not_open"
    if not thread_leads.qualifies(conn, thread["thread_id"]):
        return "no_lead"
    start = landed_at(json.loads(route["route_json"]))
    if not marked and not acknowledged and start is not None and now - start >= UNANSWERED_AFTER_SECONDS:
        return "lead_silent"


def check_notice(owner, conn, tell_id, delivery):
    """Recheck the original duty and its audience in the tell reservation."""
    import thread_leads
    import thread_tags as tags
    from sessions import VerbError
    from store_host_transfer import successor
    from store_routing import _member_answered_conn, _member_finalized_conn

    def stale():
        raise VerbError("thread_reply_superseded", phase="not_started")

    generation = delivery.get("notification_answer_generation") or delivery.get("proof_generation")
    recipient = delivery["to_stream_id"], generation
    notice = conn.execute("""SELECT * FROM v2_outbound_notices WHERE notice_id=? AND tell_id=?
        AND lease_owner=? AND recipient_stream_id=? AND terminal_at IS NULL AND delivered_at IS NULL""",
        (tell_id, tell_id, owner, recipient[0])).fetchone()
    if not notice or not thread_leads.seat_active(conn, *recipient):
        stale()
    if notice["kind"] == "thread_delivery":
        import thread_home_route
        row = conn.execute("SELECT * FROM v2_thread_lead_deliveries WHERE notice_id=?", (tell_id,)).fetchone()
        copy = None if row else thread_home_route.copy_of(conn, tell_id)
        row = row or copy
        if (not row or copy and copy["duty"]
                or not thread_leads.lead_may_read(conn, *recipient, row["thread_id"])):
            stale()
        stream, key = row["stream_id"], row["message_id"]
        # Only a non-duty information copy may match one of several live ordinary tags.
        mark = copy and thread_home_route.saved(conn, stream, key)
        if mark and mark["outcome"] == "discussion_withdrawn":
            stale()
        if copy and not mark:
            if ("thread", row["thread_id"]) not in tags.live_tags(conn, ("operator_message", stream, key)):
                stale()
        elif not selects(conn, stream, key, row["thread_id"]):
            stale()
        if not copy and row["duty"] == "lead" and (not held(conn, stream, key) or _member_finalized_conn(conn, stream, key)):
            stale()
        return
    kind, _, dispatch = tell_id.partition(":")
    dispatch, _, result = dispatch.partition(":result:")
    route = conn.execute("""SELECT * FROM v2_assistant_composite_routes
        WHERE dispatch_id=? AND routing_state='resolved'""", (dispatch,)).fetchone()
    if (not route or kind != notice["kind"]
            or successor(conn, route["route_target"], route["route_target_generation"]) != recipient):
        stale()
    stream, key = route["stream_id"], route["input_identity"]
    if kind == RETURN_KIND and result:
        import home_handover
        data = home_handover.read(conn, stream, key)
        if not data or not any(p["request_id"] == result and p.get("result_return") and p.get("notified")
                               for p in data["parts"]):
            stale()
    elif kind == RETURN_KIND:
        if not returned(conn, stream, key) or _member_finalized_conn(conn, stream, key):
            stale()
    elif (kind != "dispatch_no_reply" or held(conn, stream, key) or returned(conn, stream, key)
          or _member_answered_conn(conn, stream, key)):
        stale()
    # A transfer readdresses the notice and restarts delivery of the original
    # dispatch at intent. Keep its first attempt until that input lands.
    if route["delivery_state"] in ("intent", "committed_pending", "uncertain"):
        raise VerbError("thread_reply_waiting", phase="not_started")
    if route["delivery_state"] != "landed":
        stale()


def _notify(conn, route, thread, reason, acknowledged, note=None, *, unfinished=None, result=None):
    from outbound_notices import ensure_notice_marker
    from store_host_transfer import successor
    from store_routing import (_insert_outbound_notice_conn, _requires_classification_conn,
                               direct_reply_commands, pending_replies_command)
    from thread_tags import tag_argument

    stream, dispatch = route["stream_id"], route["dispatch_id"]
    recipient, generation = successor(conn, route["route_target"], route["route_target_generation"])
    notice = RETURN_KIND + ":" + dispatch
    if result:
        notice += ":result:" + result
        lines = [f"The result for message {route['input_identity']} returned to you ({reason}).",
                 f"Thread {thread['thread_id']}, request {result}. The first answer stands."]
    elif unfinished:
        lines = [f"Message {route['input_identity']} has unfinished parts. Answer only these parts.",
                 unfinished]
    else:
        lines = [f"Thread {thread['thread_id']}",
                 f"Message {route['input_identity']} returned to you ({reason}). Lead acknowledged: "
                 + ("yes" if acknowledged else "no"), *([f"The lead's reason: {note}"] if note else []),
                 "A final answer is still due, even after acknowledgment."]
    if not result:
        if not acknowledged and _requires_classification_conn(conn, route):
            lines.append(pending_replies_command(stream, dispatch))
        else:
            ack, final = direct_reply_commands(route)
            suffix = tag_argument(conn)
            if not acknowledged:
                lines.append(ack + suffix)
            lines.append(final + suffix)
    _insert_outbound_notice_conn(conn, notice_id=notice, kind=RETURN_KIND, dedupe_key=notice,
                                 recipient_stream_id=recipient, tell_id=notice,
                                 body=ensure_notice_marker(notice, "\n".join(lines)),
                                 metadata={"root_generation": generation})


def give_back(conn, ledger, stream, message, reason, *, note=None):
    """Return one unfinished duty on the caller's transaction. The reason may be a check of its state."""
    import thread_home_route
    import thread_registry
    from store_routing import _member_answered_conn

    route = conn.execute(f"SELECT r.*,d.thread_id {open_inputs()} AND d.message_id=? AND {HELD}",
                         (stream, message)).fetchone()
    if not route:
        return False
    thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, route["thread_id"])).fetchone()
    acknowledged = _member_answered_conn(conn, stream, message)
    now = time.time()
    if callable(reason):
        reason = reason(route, thread, acknowledged, now)
    if not reason:
        return False
    marked = thread_home_route.marked(conn, stream, message)
    if marked and (route := thread_home_route.follow_desk(conn, ledger, route)) is None:
        return False
    conn.execute("""INSERT INTO v2_thread_lead_returns
        (stream_id,message_id,thread_id,returned_at,reason,acknowledged) VALUES (?,?,?,?,?,?)""",
        (stream, message, thread["thread_id"], timestamp(now), reason, acknowledged))
    project_turn(conn, route)
    _notify(conn, route, thread, reason, acknowledged, note)
    if marked:
        thread_home_route.settle(conn, stream, message)
    return True


def _return_one(conn, ledger, stream, message):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        give_back(conn, ledger, stream, message, lambda *state: _reason(conn, ledger.store, *state))


async def return_due(composite):
    ledger = getattr(composite, "thread_ledger", None)
    if not ledger or not ledger.available:
        return
    stream = ledger.composite_stream
    import thread_lifecycle

    # Reopening is the durable return on the original timeline. Never copy the reason into the desk.
    def resume(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            thread_lifecycle.due(conn, stream)

    if await ledger.store.read_feature(lambda conn: bool(thread_lifecycle.due_returns(conn, stream))):
        await ledger.write(resume)
    messages = await ledger.store.read_feature(lambda conn: [row[0] for row in conn.execute(
        f"SELECT d.message_id {open_inputs()} AND {HELD} ORDER BY r.created_at,r.rowid", (stream,))])
    for message in messages:
        await ledger.write(lambda conn: _return_one(conn, ledger, stream, message))
    import thread_home_route
    await thread_home_route.tick(ledger)
    import home_handover
    await home_handover.drain(ledger)
    from thread_work_notice import tick
    from work_lane_vacancy import tick as tick_lane_vacancies
    await tick_lane_vacancies(ledger)
    await tick(ledger)
