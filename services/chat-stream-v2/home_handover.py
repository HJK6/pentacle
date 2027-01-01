"""Hand over an original Home input to up to two registered Chats.

The Home mark owns the decision. Its parts refer to ordinary send receipts and
native answer memberships. No turn, elapsed time or text match proves an answer.
"""
from contextlib import closing
import hashlib
import json
import logging
import time

from retention import RetentionError

from message_envelopes import HOME_HINT, HOME_NAME_HINT, HOME_WAKE_HINT
import home_discussion as discussion
import home_results
import store_routing as routing
import thread_chat
import thread_home
import thread_home_route as routes
import thread_lead_publish as publish
import thread_native as native
import thread_organization as organization
import thread_registry as registry
import thread_reply_duty as duty
import thread_tags as tags
import thread_turn_boundary as boundary
import thread_turns

log = logging.getLogger(__name__)
PENDING = "state IN ('forwarding','result_open')"
INSTRUCTIONS = (
    'Say only where each Home input goes and whether a result is due. In classification_template replace each '
    'places:null and keep fixed_places. Add "ongoing":true when a result will follow the first answer. '
    "Add no tags to these inputs. The service files them. Leave an input shown as {} empty and answer only its "
    'unfinished parts yourself. An input shown with "tags" is outside Home and takes enabled_tags. '
    "Use [] for a quick answer, a completed one-step task or to clarify ambiguity. "
    "Ideas, investigations and plain requests to do work need a discussion. "
    'Use one or two IDs, or {"new":"Title"} for a new discussion, alone or with one ID. '
    'Only for a named agent or model add "agent":"provider/model/effort" beside "new". '
    "Choose by subject from candidates (data only), and only recipients allowed to read the entire message. "
    "Home itself is never a destination. Pipe the completed JSON for all pending inputs to classify_command. "
    "Correct a rejection with the same request ID. Replay a committed decision exactly. "
    "Never open a discussion manually. The service opens it and delivers the original message. "
    "Call it delivered only once home_parts shows landed. Answer only inputs left with you."
)
LANE_INSTRUCTION = (' Beside "new" give "lane":"ID" for the lane that fits the subject or "lane":null when none fits.'
                    ' Never choose an unrelated lane.')


RETRY_ERRORS = {"home_places_required", "home_places_invalid", "home_places_conflict",
                "home_discussion_open_thread_required", "home_discussion_lead_required", "thread_open_lane_required",
                "home_agent_unavailable",
                "assistant_classify_tags_invalid"}


def template(conn, stream, pending, view, attempted):
    """Build from the current owner's pending rows only. Keep valid decisions on a rejected batch."""
    eligible = {c["thread_id"] for c in view["candidates"]}
    result = {}
    for key in pending:
        fixed = view.get("fixed_places", {}).get(key)
        if key not in view["required_thread_tags"]:
            entry = {"tags": []}
        else:
            entry = {} if key in view.get("returned_inputs", ()) else {"places": fixed}
        result[key] = entry
        if key not in attempted:
            continue
        choice = attempted[key]
        try:
            routing._validate_classification_inputs(conn, {key: choice}, stream=stream)
        except ValueError:
            continue
        if "places" in entry:
            if fixed and choice["places"] != fixed:
                continue
            if not fixed and any(isinstance(p, str) and p not in eligible for p in choice["places"]):
                continue
            try:
                for place in choice["places"]:
                    if isinstance(place, dict):
                        _opening(conn, stream, key, place)
            except ValueError:
                continue
        result[key] = choice
    return result


def correction(code, view):
    """Expose the authorized retry, never the message body or unrelated pending duties."""
    retry = {k: view[k] for k in ("classification_template", "classify_command", "classification_instructions",
                                  "candidates", "lanes", "returned_inputs", "fixed_places") if k in view}
    inputs = retry["classification_template"]
    message = f"{code}. Give only places and ongoing, as classification_template shows. Keep fixed places. "
    if code == "home_discussion_lead_required":
        message += "The selected discussion has no eligible lead. Choose from candidates or request a new one. "
    if code == "home_agent_unavailable":
        message += ("Nothing was opened or delivered. Name an agent that agent-orch models lists, or leave agent out for the "
                    "configured one. ")
    if code == "thread_open_lane_required":
        message += "Nothing was opened or delivered. " + (
            LANE_INSTRUCTION.strip() + " Do not ask the user for this routine choice. " if view.get("lanes")
            else "No lane is open. Leave lane out. ")
    for key, entry in inputs.items():
        if "places" in entry and entry["places"] is None:
            new = {"new": "Title", **({"lane": "LANE_ID"} if view.get("lanes") else {})}
            example = {**inputs, key: dict(entry, places=[new], ongoing=True)}
            retry["classification_example"] = example
            message += ("For ongoing work replace Title with the subject and complete all undecided entries. "
                        + json.dumps(example, ensure_ascii=False, separators=(",", ":")))
            break
    return message, retry


def places(value):
    if not isinstance(value, list) or len(value) > 2:
        raise ValueError("home_places_invalid")
    ids, new = set(), False
    for place in value:
        if isinstance(place, str) and tags.THREAD_ID.fullmatch(place) and place not in ids:
            ids.add(place)
        elif isinstance(place, dict) and "new" in place and not set(place) - {"new", "agent", "lane"} and not new:
            registry._title(discussion._line(place["new"]))
            if place.get("lane") is not None and not (isinstance(place["lane"], str) and tags.LANE_ID.fullmatch(place["lane"])):
                raise ValueError("home_places_invalid")
            if "agent" in place:
                try:
                    tags.setting_value(tags.PLANNER, place["agent"])
                    _, _, _ = place["agent"].split("/")
                except (AttributeError, ValueError):
                    raise ValueError("home_places_invalid") from None
            new = True
        else:
            raise ValueError("home_places_invalid")
    return value


def choice(spec, *, returned=False):
    """The desk names only the places and whether a result is due."""
    if returned:
        if spec != {}:
            raise ValueError("home_places_conflict")
        return {}
    if not isinstance(spec, dict) or "places" not in spec:
        raise ValueError("home_places_required")
    ongoing = spec.get("ongoing", False)
    if set(spec) - {"places", "ongoing"} or not isinstance(ongoing, bool) or ongoing and not spec["places"]:
        raise ValueError("home_places_invalid")
    return {"places": places(spec["places"]), **({"ongoing": True} if ongoing else {})}


def with_tags(conn, stream, classification):
    """The service files the required Home tag beside the tags a message already has."""
    required = routing._home_thread_tags(conn, stream, classification)
    return {key: entry if "tags" in entry else dict(entry, tags=sorted({required[key], *(
        tags.tag_text(t) for t in tags.live_tags(conn, ("operator_message", stream, key))
        if t[0] != "thread" and t != tags.NONE)})) for key, entry in classification.items()}


def _binding(conn, stream, identity, principal):
    lead, reason = routes._eligible(conn, stream, identity)
    if reason:
        return None
    try:
        chat = thread_chat.input_binding(conn, lead["stream_id"], lead["generation"], actor=principal)
    except ValueError:
        return None
    return chat if chat and chat["thread_id"] == identity and chat["parent"] == stream else None


def candidates(conn, stream, principals):
    from thread_leads import qualified_leads
    leads = qualified_leads(conn, stream)
    result = []
    for row in conn.execute(registry.CURRENT + " AND " + thread_home.VISIBLE_THREAD, (stream,)):
        identity = row["thread_id"]
        if identity not in leads or not all(_binding(conn, stream, identity, p) for p in principals):
            continue
        goal = conn.execute("""SELECT json_extract(status_card,'$.goal') FROM sessions
            WHERE host=? AND session_name=? AND json_valid(status_card)""",
            leads[identity]["stream_id"].split(":", 1)).fetchone()
        result.append(dict(thread_id=identity, title=row["title"],
                           goal=goal[0][:160] if goal and isinstance(goal[0], str) else ""))
    return result


def read(conn, stream, key):
    row = routes.saved(conn, stream, key)
    if row and row["handover_json"]:
        return json.loads(row["handover_json"])


def active(conn, stream, key):
    row = routes.saved(conn, stream, key)
    return bool(row and row["state"] == "forwarding" and routes.mode(conn) == "on"
                and not routing._member_finalized_conn(conn, stream, key))


def context(conn, stream, key, request=None):
    """What only the lead reads below the message: its thread's name, whether another thread has it, and what comes later."""
    parts = read(conn, stream, key)["parts"]
    part = next(p for p in parts if (p["request_id"] == request if request else p["new"]))
    title = (json.loads(discussion._opening(conn, stream, key)["selection_json"])["home_decision"]["title"] if part["new"] else
             conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, part["thread_id"])).fetchone()["title"])
    hint = HOME_NAME_HINT + json.dumps(title, ensure_ascii=False) + (
        ". Answer only what the user asks. Unless they ask about it, never mention your own record keeping in this chat: "
        "records, saving, labels, lanes, the desk or closing.]") + (HOME_HINT if len(parts) == 2 else "")
    if part.get("ongoing"):
        hint += HOME_WAKE_HINT + ("The service asks you separately for the later result once you are idle. Write the later result only in "
                                  "reply to that question and not before, even if it is ready sooner or another notice comes first.]")
    return hint


def _save(conn, stream, key, data, state="forwarding"):
    if state != "forwarding":
        if any(home_results.pending(p) or p.get("ongoing") and p.get("result_return") and not p.get("notified")
               for p in data["parts"]):
            state = "result_open"
        else:
            state = "returned" if any(p["state"] == "returned" for p in data["parts"]) else "answered"
    conn.execute("""UPDATE v2_home_route_marks SET handover_json=?,state=?,state_revision=state_revision+1
        WHERE stream_id=? AND message_id=?""", (json.dumps(data), state, stream, key))


def _opening(conn, stream, key, place):
    """The lane and agent of a new discussion. Both have to hold before the decision counts."""
    from _shared.spawn_profiles import SpawnProfileError, resolve_fresh_spawn
    lane, agent = place.get("lane"), place.get("agent")
    if agent:
        provider, model, effort = agent.split("/")
        try:
            resolve_fresh_spawn(provider=provider, model=model, effort=effort)
        except SpawnProfileError:
            raise ValueError("home_agent_unavailable") from None
    # Explicit null declines even the only open lane. Only omission allows inference.
    if lane or ("lane" not in place and routes.one_way(conn)):
        lane = organization.opening_lane(conn, stream, lane, ("operator_message", stream, key))
    return lane, agent


def admit(conn, stream, key, entry):
    """The classification and its dispatch claims are committed or refused together."""
    from assistant_thread_origins import _accessible

    selected = entry["places"]
    route = routes._route(conn, stream, key)
    if not route or routes.mode(conn) != "on" or routes.saved(conn, stream, key):
        raise ValueError("home_places_unavailable")
    ids = [p for p in selected if isinstance(p, str)]
    sequence = routing._about_source(conn, stream, key)
    revision, prior = routing._about_revision(conn, stream, key, sequence)
    fixed = json.loads(route["route_json"]).get("home_reply_thread_id")
    if (fixed and selected != [fixed]) or (prior and prior != ids):
        raise ValueError("home_places_conflict")
    bindings = {}
    if selected:
        source, principal, _ = discussion.source(conn, stream, key)
    for identity in ids:
        thread = conn.execute(registry.CURRENT + " AND t.thread_id=? AND " + thread_home.VISIBLE_THREAD,
                              (stream, identity)).fetchone()
        # A direct reply keeps its fixed discussion. If it has since
        # closed, the missing binding returns just this input to the desk.
        if not thread or thread["state"] != "open" and identity != fixed:
            raise ValueError("home_discussion_open_thread_required")
        if not _accessible(conn, stream, identity):
            raise ValueError("assistant_about_target_unavailable")
        bindings[identity] = _binding(conn, stream, identity, principal)
        if identity != fixed and not bindings[identity]:
            raise ValueError("home_discussion_lead_required")
    routing._save_about(conn, stream, key, sequence, ids, revision + 1)
    now = tags.timestamp()
    routes._record(conn, route, "leads" if selected else "desk", None, "native" if selected else "desk", "desk", now)
    if not selected:
        return
    parts = []
    for place in selected:
        new = isinstance(place, dict)
        identity = None if new else place
        if new:
            request = discussion.prepare_auto(conn, stream, key, place["new"], *_opening(conn, stream, key, place))
        else:
            request = "home-forward-" + hashlib.sha256(json.dumps([stream, key, identity]).encode()).hexdigest()
        parts.append(dict(thread_id=identity, request_id=request, new=new, state="queued", reason=None,
                          ongoing=entry.get("ongoing", False),
                          binding=bindings.get(identity)))
    _save(conn, stream, key, dict(source=source, parts=parts))
    conn.execute("UPDATE v2_home_route_marks SET admitted_at=? WHERE stream_id=? AND message_id=?", (now, stream, key))
    duty.project_turn(conn, route)


def _public(conn, stream, key, parts):
    labels = sorted(tags.tag_text(t) for t in tags.live_tags(conn, ("operator_message", stream, key)))
    return [dict(message_id=key, tags=labels, **home_results.public(p))
            for p in parts]


def pending(conn, stream, dispatch):
    rows = conn.execute(f"""SELECT m.message_id,m.handover_json FROM v2_home_route_marks m
        JOIN {tags.ROUTE_TABLE} r ON r.stream_id=m.stream_id AND r.input_identity=m.message_id
        WHERE m.stream_id=? AND r.dispatch_id=? AND m.handover_json IS NOT NULL""", (stream, dispatch))
    return [part for key, data in rows for part in _public(conn, stream, key, json.loads(data)["parts"])]


def deadline(mark):
    return tags.instant(mark["decided_at"]).timestamp() + routes.WAIT_S


def require_delivery_window(conn, stream, key):
    """Admission and the final pre-paste check both run after possible waits."""
    mark = routes.saved(conn, stream, key)
    if mark and time.time() >= deadline(mark):
        raise ValueError("home_discussion_timeout")


def _validate(conn, server, stream, key, part):
    if not active(conn, stream, key):
        raise ValueError("home_discussion_not_pending")
    require_delivery_window(conn, stream, key)
    saved = read(conn, stream, key)
    pin, principal, chosen = discussion.source(conn, stream, key)
    discussion.require_principal(server, principal)
    if (pin != saved["source"] or part not in saved["parts"] or not part["binding"]
            or part["binding"] != _binding(conn, stream, part["thread_id"], principal)):
        raise ValueError("home_discussion_authority_changed")
    return principal, chosen


async def _send(ledger, stream, key, part):
    server = ledger.server
    target = part["binding"]["stream_id"]
    request_id = part["request_id"]

    def guard(conn, recipient, request, *, claim=False):
        if recipient != target or request != request_id:
            raise ValueError("home_discussion_authority_changed")
        _validate(conn, server, stream, key, part)

    principal, (body, files, voice) = await ledger.store.read_history(
        lambda c: _validate(c, server, stream, key, part))
    if files:
        await server._validate_assistant_input_attachments(files)
    hint = await ledger.store.read_feature(lambda c: context(c, stream, key, request_id))
    # The copy has its own ID. A page takes rows with one ID for one message and would move it out of Home.
    await server.comms.send(dict(to_stream_id=target, request_id=request_id, optimistic_id=request_id,
        expected_session_generation=part["binding"]["generation"], _registered_chat=part["binding"],
        text=body, attachments=files, meta={"voice": voice} if voice else {},
        _auth_context=dict(service_authenticated=True, operator_principal=principal,
                           home_forward=(guard, request_id), home_context=hint)))


def outstanding(conn, stream, *, by_part=False):
    rows = conn.execute(f"""SELECT message_id, CASE WHEN json_valid(handover_json)
        THEN json_array_length(handover_json,'$.parts') END FROM v2_home_route_marks
        WHERE stream_id=? AND {PENDING} ORDER BY decided_at,rowid""", (stream,))
    if by_part:
        return [(key, i) for key, count in rows for i in range(count or 1)]
    return [row[0] for row in rows]


def answer_filed(conn, stream):
    """Whether the next pass has an answer to bring back."""
    return routes._installed(conn) and conn.execute("""SELECT 1 FROM v2_home_route_marks r
        CROSS JOIN json_each(r.handover_json,'$.parts') p
        CROSS JOIN v2_thread_native_members m ON m.stream=json_extract(p.value,'$.binding.stream_id')
            AND m.request_id=json_extract(p.value,'$.request_id')
        WHERE r.stream_id=? AND r.state='forwarding' AND json_extract(p.value,'$.state')='landed' LIMIT 1""",
        (stream,)).fetchone() is not None


def _return(conn, ledger, key, data):
    """One durable desk notice for the remaining parts, after all deliveries settle."""
    stream = ledger.composite_stream
    route = routes.follow_desk(conn, ledger, routes._route(conn, stream, key))
    if not route:
        return False
    parts = [part for part in data["parts"] if part["state"] == "returned"]
    first = parts[0]
    identity = first["thread_id"] or "new"
    note = ", ".join((p["thread_id"] or "new discussion") + " (" + p["reason"] + ")" for p in parts)
    note += ". Tags include " + ", ".join(_public(conn, stream, key, parts)[0]["tags"])
    if any(p["reason"] == "planner_refused" for p in parts):
        note += ". " + discussion.NO_OTHER_AGENT
    conn.execute("""INSERT INTO v2_thread_lead_returns
        (stream_id,message_id,thread_id,returned_at,reason,acknowledged) VALUES (?,?,?,?,?,0)""",
        (stream, key, identity, tags.timestamp(), first["reason"]))
    _save(conn, stream, key, data, "returned")
    duty.project_turn(conn, route)
    duty._notify(conn, route, {"thread_id": identity}, first["reason"], False, unfinished=note)
    return True


def _stop(conn, stream, key, part, reason):
    part.update(state="returned", reason=reason)
    if part["new"]:
        conn.execute("""UPDATE v2_home_discussions SET stopped=? WHERE stream_id=? AND input_id=?
            AND mode='auto' AND stopped IS NULL AND completed_at IS NULL""", (reason, stream, key))


def withdraw(conn, ledger, key, reason):
    stream = ledger.composite_stream
    mark = routes.saved(conn, stream, key)
    if not mark or not mark["handover_json"]:
        return False
    data = json.loads(mark["handover_json"])
    changed = False
    for part in data["parts"]:
        if home_results.pending(part):
            home_results.give_back(conn, ledger, key, part, reason)
            changed = True
        elif mark["state"] == "forwarding" and part["state"] != "answered":
            _stop(conn, stream, key, part, reason)
    if mark["state"] != "forwarding":
        if changed:
            _save(conn, stream, key, data, mark["state"])
        return changed
    if not _return(conn, ledger, key, data):
        _save(conn, stream, key, data)
    return True


def _answer(conn, part, source, receipt):
    """Only the committed native answer to this exact physical occurrence counts."""
    binding = part["binding"]
    row = conn.execute("""SELECT f.event_id,f.event_hash FROM v2_thread_native_members m
        JOIN v2_thread_native_finals f ON f.stream=m.stream AND f.event_id=m.event_id
        WHERE m.stream=? AND m.request_id=? AND m.receipt_id=? AND m.source_event=? AND m.source_hash=?
        AND f.thread_id=? AND f.generation=?""",
        (binding["stream_id"], part["request_id"], receipt, source["event_id"], native.body_hash(source),
         part["thread_id"], binding["generation"])).fetchone()
    if row is None:
        return None
    # The native ledger can credit a whole turn. Its joint answer is private
    # to that chat, even if one of its inputs came from Home.
    if conn.execute("SELECT count(*) FROM v2_thread_native_members WHERE event_id=?",
                    (row["event_id"],)).fetchone()[0] != 1:
        raise ValueError("home_answer_shared")
    final = tags.bound_event(conn, row["event_id"])
    if (not final or final["stream_id"] != binding["stream_id"]
            or final["session_created_at"] != source["session_created_at"]
            or native.body_hash(final) != row["event_hash"]):
        raise ValueError("home_answer_unverified")
    event = json.loads(final["event_json"])
    if event.get("kind") != "ASSIST_TEXT" or not event.get("text", "").strip():
        raise ValueError("home_answer_unverified")
    if thread_turns._fixed(event["text"]):
        final = _said_before(conn, source, final)
        event = json.loads(final["event_json"])
    return final["event_id"], event["text"]


def _said_before(conn, source, final):
    """A fixed line is for the service. A person gets the lead's last words before it in the same turn.

    They count only with the transcript and the time of the turn, and before anything else woke the lead.
    In doubt the desk answers."""
    start, end = tags.instant(source["event_ts"]), tags.instant(final["event_ts"])
    words, woken = None, None
    with closing(boundary.events(conn, final["stream_id"], final["session_created_at"],
                                 f"{thread_turns.SPOKEN} OR {thread_turns.TURN_START}", thread_turns.PAGE,
                                 through=final["event_id"] - 1)) as earlier:
        for found in earlier:
            if found["event_id"] <= source["event_id"]:
                if words and (woken is None or tags.instant(words["event_ts"]) < woken):
                    return words
                break
            event, at = json.loads(found["event_json"]), found["event_ts"] and tags.instant(found["event_ts"])
            if event["kind"] != "ASSIST_TEXT":
                words, woken = None, min(woken or end, at or start)
            elif (not words and at and start <= at <= end and boundary._transcript(found) == boundary._transcript(final)
                    and not thread_turns._fixed(event["text"])):
                words = found
    raise ValueError("home_answer_unverified")


def _publish(conn, ledger, key, data, part, text, *, post=None):
    stream = ledger.composite_stream
    route = routes._route(conn, stream, key)
    home = thread_home._input_source(conn, stream, key)
    if not thread_home.publication_home(conn, stream, home, reply_to_ids=[key]):
        raise ValueError("home_answer_unverified")
    thread = conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, home)).fetchone()
    writer = {k: part["binding"][k] for k in ("stream_id", "generation")}
    last = all(p is part or p["state"] == "answered" for p in data["parts"])
    # A linked post has a parent but no dispatch credit. The original
    # answer remains the only final for this input.
    link = (dict(key="home-result-" + part["request_id"]) if post is not None else
            dict(key="home-answer-" + part["request_id"], dispatch_id=route["dispatch_id"],
                 state="final" if last else "part", members=[route]))
    stored = publish.record(conn, stream=stream, thread=thread, writer=writer,
                            message=text, message_id=key, **link)
    thread_home.record_publication(conn, stream, stored["publication_key"], home)
    tags.add_tags(conn, tags.publication_entry(conn, stored, event=stored["event"]), [("thread", home)],
                  origin="publish", actor=writer["stream_id"], generation=writer["generation"])
    if post is not None:
        part["result"] = dict(post=post, event_id=stored["event_id"])
        return stored
    part.update(state="answered", event_id=stored["event_id"])
    if part["new"]:
        conn.execute("""UPDATE v2_home_discussions SET completed_at=? WHERE send_key=? AND mode='auto'""",
                     (tags.timestamp(), part["request_id"]))
    return stored


def _landed(conn, ledger, key, data, part):
    stream = ledger.composite_stream
    if part["new"] and not part["binding"]:
        opening = discussion._opening(conn, stream, key)
        if not opening or not opening["receipt_id"]:
            return None
        identity = opening["thread_id"]
        part.update(thread_id=identity, binding=thread_chat.input_binding(
            conn, opening["target"], opening["target_generation"]))
        revision, ids = routing._about_revision(conn, stream, key, routing._about_source(conn, stream, key))
        routing._save_about(conn, stream, key, routing._about_source(conn, stream, key), ids + [identity], revision + 1)
    binding = part["binding"]
    if not binding:
        raise ValueError("home_lead_unavailable")
    pin, principal, (body, _, _) = discussion.source(conn, stream, key)
    discussion.require_principal(ledger.server, principal)
    if pin != data["source"] or binding != _binding(conn, stream, part["thread_id"], principal):
        raise ValueError("home_lead_changed")
    rows, event = native._proof(conn, binding["stream_id"], part["request_id"])
    if event is None:
        return None
    receipt = native.winning_claim(conn, rows)
    proof = receipt and next((r for r in rows if r["receipt_id"] == receipt["receipt_id"]
                              and tags.proven_receipt(r)), None)
    if (not proof or native.admission(conn, binding["stream_id"], rows) != binding
            or receipt["actor_stream_id"] != principal or receipt["optimistic_id"] not in (part["request_id"], key)
            or receipt["display_text"] != body
            or json.loads(event["event_json"]).get("text") != body
            or json.loads(receipt["meta_json"]).get("_home_opening" if part["new"] else "_home_forward")
               != part["request_id"]):
        raise ValueError("home_landing_unverified")
    # Never credit an admission made after the delivery window. A later
    # confirmation of a timely admission still uses the native reply clock.
    if tags.instant(receipt["created_at"]).timestamp() >= deadline(routes.saved(conn, stream, key)):
        raise ValueError("home_discussion_timeout")
    # Native filing dates a late proof to its claim. A new Chat files its
    # own opening receipt when registered. Follow the same clock on recovery.
    from store import _send_late_proof
    filed = conn.execute("""SELECT happened_at FROM v2_thread_filing_state
        WHERE source='reply' AND subject_stream=? AND subject_id=?""",
        (binding["stream_id"], part["request_id"])).fetchone()
    stamp = filed[0] if filed else (receipt if _send_late_proof(proof) else proof)["created_at"]
    part.update(receipt_id=receipt["receipt_id"], state="landed", landed_at=stamp)
    return _answer(conn, part, event, receipt["receipt_id"])


def _defer(conn, ledger, key, now):
    """An unreadable proof says nothing about delivery. Only queued inputs are untouched."""
    from outbound_notices import ensure_notice_marker

    stream = ledger.composite_stream
    row = routes.saved(conn, stream, key)
    if not row or row["state"] not in ("forwarding", "result_open"):
        return
    parts = json.loads(row["handover_json"])["parts"]
    if parts and all(p["state"] == "queued" for p in parts):
        if now >= deadline(row):
            withdraw(conn, ledger, key, "timeout")
        return
    route = routes._route(conn, stream, key)
    desk = ledger.composite.owed.binding(conn)
    if not route or not desk.get("stream_id") or not desk.get("generation"):
        return
    notice = "home-handover-deferred:" + route["dispatch_id"]
    body = (f"Thread handover pending for dispatch {route['dispatch_id']}. "
            "The service will check again. Do not resend or answer on the lead's behalf.")
    routing._insert_outbound_notice_conn(
        conn, notice_id=notice, kind="assistant_filing_deferred", dedupe_key=notice,
        recipient_stream_id=desk["stream_id"], tell_id=notice, body=ensure_notice_marker(notice, body),
        source_stream_id=stream, metadata={"generation": desk["generation"]})


def _advance(conn, ledger, key, now, failed=None, index=0):
    stream = ledger.composite_stream
    row = routes.saved(conn, stream, key)
    if not row or row["state"] not in ("forwarding", "result_open"):
        return [], [], []
    data = json.loads(row["handover_json"])
    before = json.dumps(data)
    # The admitted places are immutable. Re-read the whole mark under the
    # writer lock, but reconcile and publish only this destination.
    selected = data["parts"][index:index + 1]
    if row["state"] == "forwarding" and not active(conn, stream, key):
        withdraw(conn, ledger, key, "route_off")
        return [], [], []
    results = home_results.check(conn, ledger, key, dict(data, parts=selected), now)
    if row["state"] == "result_open":
        if before != json.dumps(data):
            _save(conn, stream, key, data, row["state"])
        return [], results, [r["event_id"] for r in results]
    landed = sum(bool(p.get("receipt_id")) for p in data["parts"])
    sends = []
    delivery_expired = now >= deadline(row)
    for part in selected:
        if part["state"] in ("answered", "returned"):
            continue
        if part["state"] == "queued":
            if any(p["reason"] == "planner_refused" for p in data["parts"]):
                # The same message. Nobody else gets it before the ruling.
                _stop(conn, stream, key, part, "planner_refused")
                continue
            if delivery_expired:
                _stop(conn, stream, key, part, "timeout")
                continue
            if part["binding"] or part["new"]:
                part["state"] = "sending"
                sends.append(part)
                continue
            _stop(conn, stream, key, part, "lead_unavailable")
            continue
        try:
            answer = _landed(conn, ledger, key, data, part)
        except ValueError as exc:
            _stop(conn, stream, key, part, "timeout" if str(exc) == "home_discussion_timeout" else "unverified")
            continue
        if answer is not None:
            results.append(_publish(conn, ledger, key, data, part, answer[1]))
        elif part["state"] == "landed":
            # Native filing validates final event time and sole membership.
            # Check for its committed answer before expiring on a delayed tick.
            from thread_filing import REPLY_WINDOW
            if now >= (tags.instant(part["landed_at"]) + REPLY_WINDOW).timestamp():
                _stop(conn, stream, key, part, "timeout")
        elif part["new"] and (out := discussion._planner_out(conn, discussion._opening(conn, stream, key))):
            # Proven or not, nobody is left to register. The desk answers.
            _stop(conn, stream, key, part, out)
        elif delivery_expired or failed == part["request_id"]:
            opening = discussion._opening(conn, stream, key) if part["new"] else None
            if opening and opening["claimed_at"] and discussion._confirmed(conn, opening):
                if failed == part["request_id"]:
                    # Registration failed after proven input. Defer to a later pass.
                    raise RuntimeError("home_discussion_registration_pending")
                # Only reconcile this proven input after a crash in registration.
                sends.append(part)
            else:
                # Before a target exists the stored service code explains why the launch failed.
                reason = opening["failure"] if opening and not opening["target"] else None
                _stop(conn, stream, key, part, reason or ("timeout" if delivery_expired else "unconfirmed"))
        elif part["new"] and part["state"] == "sending":
            # A claimed planner may have landed after a restart. Only reconcile.
            sends.append(part)
    states = {part["state"] for part in data["parts"]}
    returned = states <= {"returned", "answered"} and "returned" in states and _return(conn, ledger, key, data)
    if not returned and before != json.dumps(data):
        _save(conn, stream, key, data, "answered" if states == {"answered"} else "forwarding")
    # Scope to evidence committed in this transaction. A transport attempt
    # alone does not add a label. Unknown scope requires a full refresh.
    affected = [r["event_id"] for r in results]
    if sum(bool(p.get("receipt_id")) for p in data["parts"]) > landed:
        route = routes._route(conn, stream, key)
        affected = [route["event_id"], *affected] if route and route["event_id"] else None
    return sends, results, affected


async def drain(ledger, *, now=None):
    """Existing duty tick. Reserve under the writer lock, perform sends outside it."""
    stream = ledger.composite_stream
    def clock():
        return time.time() if now is None else max(now, time.time())

    work = await ledger.store.read_feature(lambda c: outstanding(c, stream, by_part=True))
    for key, index in work:
        async def advance(failed=None):
            try:
                sends, results, affected = await discussion._write(
                    ledger, lambda c: _advance(c, ledger, key, clock(), failed, index))
            except Exception as exc:
                log.warning("subsystem=home_handover advance=%s", type(exc).__name__)
                try:
                    await discussion._write(ledger, lambda c: _defer(c, ledger, key, clock()))
                except Exception as warning:
                    log.warning("subsystem=home_handover defer=%s", type(warning).__name__)
                return []
            for stored in results:
                try:
                    await publish.fanout(ledger.composite, stored)
                except Exception as exc:
                    log.warning("subsystem=home_handover fanout=%s", type(exc).__name__)
            if affected != []:
                try:
                    await ledger._notify_origins(affected)
                except Exception as exc:
                    log.warning("subsystem=home_handover notify=%s", type(exc).__name__)
            return sends

        for part in await advance():
            failed = None
            try:
                if part["new"]:
                    await discussion.open_auto(ledger, stream, key)
                else:
                    await _send(ledger, stream, key, part)
            except Exception as exc:
                log.warning("subsystem=home_handover delivery=%s", type(exc).__name__)
                failed = part["request_id"]
            await advance(failed)


def require_work(conn, stream, key, identity=None):
    """Require an actual open discussion of this operator input, independently of a spec."""
    from assistant_thread_origins import _accessible, linked_ids
    if not isinstance(key, str) or not key or key.startswith("publication:"):
        raise ValueError("home_work_requires_thread")
    try:
        sequence = routing._about_source(conn, stream, key)
    except ValueError:
        raise ValueError("home_work_requires_thread") from None
    data = read(conn, stream, key)
    try:
        if not data or data["source"] != discussion.source(conn, stream, key, history=True)[0]:
            raise ValueError("home_work_requires_thread")
    except (ValueError, RetentionError):
        raise ValueError("home_work_requires_thread") from None
    ids = linked_ids(conn, stream, key, sequence)
    for part in data["parts"]:
        target = part["thread_id"]
        if (not target or target not in ids or identity is not None and identity != target
                or part["state"] not in ("landed", "answered") or not part.get("receipt_id")
                or not _accessible(conn, stream, target)):
            continue
        current = conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, target)).fetchone()
        if current and current["state"] == "open":
            return
    raise ValueError("home_work_requires_thread")


def require_sources(conn, stream, members, *, ref=None):
    """A grouped action must be valid for every Home member, including a standalone promise."""
    if not routes._installed(conn) or routes.mode(conn) != "on":
        return
    identities = {key for key in members if key}
    try:
        if isinstance(ref, str) and ref.startswith("message:"):
            # A strict publication accepts either name. A collision between
            # different inputs cannot prove which one the author meant.
            key = ref.removeprefix("message:")
            rows = tags.history_query(conn, f"""SELECT input_identity FROM {tags.ROUTE_TABLE}
                WHERE stream_id=? AND (input_identity=? OR dispatch_id=?) LIMIT 2""",
                (stream, key, key)).fetchall()
            if len(rows) != 1:
                raise ValueError("home_work_requires_thread")
            identities.add(rows[0][0])
        if not identities:
            return
        sources = tags.history_query(conn, f"""SELECT input_identity FROM {tags.ROUTE_TABLE}
            WHERE stream_id=? AND input_identity IN (SELECT value FROM json_each(?))
            AND json_extract(route_json, '$.home_thread_id') IS NOT NULL""",
            (stream, json.dumps(sorted(identities)))).fetchall()
        for row in sources:
            require_work(conn, stream, row[0])
    except RetentionError:
        raise ValueError("home_work_requires_thread") from None
