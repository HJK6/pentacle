"""Open a planner from a proven Home message, with one durable claim before launch."""
import asyncio
import hashlib
import json
import re

import agent_stop
from _shared.operator_auth import CLIENT_KINDS
import thread_chat
import thread_direct
import thread_home
import thread_leads
import thread_organization as organization
import thread_record
import thread_registry
import thread_tags as tags
import thread_turns
from store_assistant_binding import _seat_conn
from store_lifecycle_authority import configured, effective


NO_OTHER_AGENT = "Answer it yourself. Give this message to no other agent before the ruling on the refusal."


def enabled(conn):
    return tags.setting(conn, tags.HOME_DISCUSSIONS) != "off"


_APPROVAL_TITLE = re.compile(r"Enable Home idea discussions(?: with the [A-Za-z0-9]+-reviewed rule)?")
_APPROVAL_REQUEST = re.compile(r"Approve the reviewed plan and turn on Home idea discussions "
                               r"once the instructions are ready\?(?:\s|$)")
_APPROVAL_OPTIONS = [{"label": "Approve and enable", "value": "enable"},
                     {"label": "Keep discussions off", "value": "hold"}]


def approved_setting(conn, ledger, question_id):
    """Check the immutable thread question and its resolution in one specialist snapshot."""
    import thread_public_append

    with tags.open_questions(ledger.questions_path) as db:
        db.execute("BEGIN")
        q = dict(tags.question_row(db, question_id) or {})
        if q.get("state") not in ("answered", "consumed"):
            return False
        notice = dict(db.execute("SELECT * FROM notifications WHERE notification_id=?",
                                 (q["notification_id"],)).fetchone() or {})
    if notice.get("producer") != "agent_question.v1" or notice.get("state") != "answered":
        return False
    producer = q["producer_stream_id"]
    if (not q["origin_thread_id"] or not q["producer_session_generation"]
            or not producer or producer != notice["answer_to_stream_id"]
            or thread_direct.reserved_name(producer) or thread_direct.membership(conn, producer)
            or not q["answered_at"] or q["answered_at"] != notice["resolved_at"]
            or not q["dedup_key"] or q["dedup_key"] != notice["dedup_key"]):
        return False
    thread_public_append.desk_cleanup_sources(conn, ledger, q["origin_thread_id"])
    envelope = json.loads(q["envelope"])
    answer = json.loads(q["answer"])
    required = ("schema_version", "question_id", "created_at", "answered_at", "producer_stream_id",
                "producer_session_generation", "dedup_key")
    if (q["schema_version"] != 1 or any(envelope.get(k) != q[k] for k in required)
            or any(k in envelope and envelope[k] != q[k] for k in ("origin_thread_id", "notification_id"))
            or envelope.get("answer") != answer or envelope.get("_assistant_composite_question_proxy")):
        return False
    if (envelope.get("title") != notice["title"] or envelope.get("body") != notice["body"]
            or not _APPROVAL_TITLE.fullmatch(notice["title"]) or not _APPROVAL_REQUEST.match(notice["body"])
            or envelope.get("response_mode") != "single_choice" or envelope.get("allow_custom") is not True
            or envelope.get("default_action") is not None or envelope.get("options") != _APPROVAL_OPTIONS
            or envelope.get("card") != dict(v=1, kind="approval", subkind="permission", recommended="enable")):
        return False
    actions = [dict(kind="yes_no", action_id=f"a{i}", choice=i == 0, label=option["label"],
                    value=dict(schema_version=1, question_id=question_id, answer=option["value"]))
               for i, option in enumerate(_APPROVAL_OPTIONS)]
    return (json.loads(notice["actions"]) == actions
            and _approved_answer(q, answer, json.loads(notice["resolution"]), actions[0]))


def _approved_answer(q, answer, resolution, action):
    from _shared.notifications_store import _canonical_resolution_intent

    # The v2 daemon stamps these fields from the authenticated connection. It
    # records the operator's client kind, not a credential for later revalidation.
    client = answer.get("actor_client")
    if client not in CLIENT_KINDS or answer.get("claimed_by") != resolution.get("claimed_by"):
        return False
    for record in (answer, resolution):
        if (record.get("actor_class") != "direct_operator" or record.get("actor_verified") is not True
                or record.get("actor_stream_id") is not None or record.get("actor_client") != client
                or record.get("by") != "operator" or record.get("at") != q["answered_at"]
                or record.get("action_kind") != "yes_no" or record.get("action_id") != action["action_id"]
                or record.get("choice") is not True or record.get("selections") != ["enable"]
                or any(record.get(k) is not None for k in ("custom_text", "note", "text", "source"))):
            return False
    # notification.resolve stores the selection alone. prompt.answer also
    # copies the action's value and label into the resolution.
    value = resolution.get("value")
    if (value not in (None, action["value"]) or answer.get("value") != value
            or resolution.get("label") != (action["label"] if value else None)
            or answer.get("label") != (action["label"] if value else "yes_no")
            or answer.get("notification_id") != q["notification_id"]):
        return False
    intent = _canonical_resolution_intent(
        notification_id=q["notification_id"], action_id=action["action_id"], action_kind="yes_no",
        choice=True, value=value, selections=["enable"], text=None, custom_text=None, note=None)
    owner = dict(schema="v2_notification_answer_v1", question_id=q["question_id"],
                 notification_id=q["notification_id"], producer_stream_id=q["producer_stream_id"],
                 producer_session_generation=q["producer_session_generation"], canonical_intent=intent)
    return resolution.get("canonical_intent") == intent and resolution.get("v2_answer_delivery") == owner


def _line(value):
    try:
        if not isinstance(value, str) or len(value) > 200:
            raise ValueError
        return tags.normalize_none_reason(value)
    except ValueError as exc:
        raise ValueError("home_decision_line_invalid: use one nonblank line of at most 200 characters") from exc


def _selection(body, images, voice, decision):
    keys = decision.get("attachment_ids")
    available = {image["key"]: image for image in images}
    if (not isinstance(keys, list) or not all(isinstance(k, str) and k in available for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("home_decision_attachments_invalid")
    quotes = decision.get("quotes")
    if decision.get("whole") is True and "quotes" not in decision:
        text = body
    elif "whole" not in decision and isinstance(quotes, list) and quotes:
        end = 0
        for quote in quotes:
            if not isinstance(quote, str) or not quote.strip():
                raise ValueError("home_decision_quote_invalid")
            start = body.find(quote)
            if start < end or body.rfind(quote) != start:
                raise ValueError("home_decision_quote_invalid: use unique, ordered, nonoverlapping exact quotes")
            end = start + len(quote)
        text, voice = "\n\n".join(quotes), None
    else:
        raise ValueError("home_decision_selection_required")
    if not text.strip() and not keys:
        raise ValueError("home_decision_selection_empty")
    return text, [available[k] for k in keys], voice


def source(conn, stream, key, decision=None, *, history=False):
    """Reconstruct only from the original trusted, landed operator receipt."""
    proof = thread_home._input_proof(conn, stream, key, history=history)
    if not proof or not thread_home.input_owner(conn, stream, key, proof["thread_id"]):
        raise ValueError("home_decision_source_unverified")
    sql = f"""SELECT r.*, s.display_text, s.attachments_json AS landed_images, s.meta_json AS landed_meta
        FROM {tags.ROUTE_TABLE} r JOIN {tags.RECEIPT_TABLE} s
        ON s.to_stream_id=r.stream_id AND s.request_id=r.input_request_id
        WHERE r.stream_id=? AND r.input_identity=? AND s.receipt_id=?"""
    args = (stream, key, proof["receipt_id"])
    row = (tags.history_query(conn, sql, args, receipt_stream=stream) if history else conn.execute(sql, args)).fetchone()
    if not row or row["display_text"] != row["body"] or row["landed_images"] != row["attachments_json"]:
        raise ValueError("home_decision_source_unverified")
    try:
        media = thread_record.media(conn, row, operator_view=True, receipt_meta=row["landed_meta"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("home_decision_source_unverified") from exc
    voice = media.get("voice")
    if voice:
        seconds = voice["duration_s"]
        if type(seconds) not in (int, float) or not 0.001 <= seconds <= 600 or not row["body"].strip():
            raise ValueError("home_decision_source_unverified")
    digest = hashlib.sha256(json.dumps([row["actor_stream_id"], row["body"], media], sort_keys=True).encode()).hexdigest()
    pin = {"receipt_id": proof["receipt_id"], "digest": digest}
    whole = row["body"], media.get("attachments", []), voice
    return pin, row["actor_stream_id"], whole if decision is None else _selection(*whole, decision)


def _reference(conn, stream, key, reference):
    if isinstance(reference, str):
        kind, _, target = reference.partition(":")
        if kind == "message":
            owner = thread_home._owner(conn, stream)
            prior = thread_home._input_source(conn, stream, target)
            current = thread_home._input_source(conn, stream, key)
            if (owner and thread_home.input_owner(conn, stream, target, prior) == owner
                    and thread_home.input_owner(conn, stream, key, current) == owner
                    and conn.execute(f"""SELECT 1 FROM {tags.ROUTE_TABLE} prior JOIN {tags.ROUTE_TABLE} current
                        ON current.stream_id=prior.stream_id AND prior.rowid<current.rowid
                        WHERE current.stream_id=? AND current.input_identity=? AND prior.input_identity=?""",
                                     (stream, key, target)).fetchone()):
                return
        if (kind == "thread" and thread_direct.audience(conn, target) is None and conn.execute(
                thread_registry.CURRENT + " AND t.thread_id=? AND " + thread_home.VISIBLE_THREAD,
                (stream, target)).fetchone()):
            return
    raise ValueError("home_decision_reference_invalid: cite an earlier message:ID or existing thread:ID")


def validate(conn, stream, key, entry, spec, previous):
    """Only explicit, revision-checked corrections can change a saved decision."""
    old = previous.get("home_decision") if previous else None
    if previous is not None and "home_decision" not in spec:
        if old:
            if old["kind"] == "new_discussion" and "idea" not in entry["tags"]:
                raise ValueError("home_decision_start_invalid")
            entry.update({k: previous[k] for k in ("home_decision", "source") if k in previous})
        return
    decision = spec.get("home_decision")
    if not isinstance(decision, dict) or (previous is not None and not old):
        raise ValueError("home_decision_required: choose new_discussion, direct_action, continue or no_action")
    kind = decision.get("kind")
    if "whole" in decision and decision["whole"] is not True:
        raise ValueError("home_decision_selection_required")
    if kind == "new_discussion":
        retired = _opening(conn, stream, key)
        if retired and (retired["stopped"] or retired["mode"] == "auto"):
            # A retired Start stays retired, so a fresh one could never get its duty. A tag-only edit keeps it.
            raise ValueError("home_discussion_retired")
        if "idea" not in entry["tags"] or decision.keys() - {
                "kind", "title", "whole", "quotes", "attachment_ids", "fix_reason"}:
            raise ValueError("home_decision_start_invalid")
        _line(decision.get("title"))
        thread_registry._title(decision["title"])
        if "fix_reason" in decision:
            _line(decision["fix_reason"])
        entry["source"] = source(conn, stream, key, decision)[0]
    elif kind == "direct_action" and set(decision) == {"kind", "reason"}:
        _line(decision["reason"])
    elif kind == "continue" and set(decision) == {"kind", "reference"}:
        reference = decision["reference"]
        _reference(conn, stream, key, reference)
        if reference.startswith("thread:"):
            from thread_home_route import ids_of
            associations = entry.get("about_thread_ids")
            if associations is None:
                associations = ids_of(conn, stream, key)
            if reference.removeprefix("thread:") not in associations:
                raise ValueError("assistant_mark_thread_mismatch: include the continued thread in about_thread_ids")
    elif decision != {"kind": "no_action"}:
        raise ValueError("home_decision_invalid")
    entry["home_decision"] = decision


def pending(conn, stream, key):
    return conn.execute("""SELECT p.* FROM v2_assistant_classification_passes p
        WHERE p.stream_id=? AND p.state IN ('pending','acknowledged')
        AND EXISTS (SELECT 1 FROM json_each(p.member_ids_json) WHERE value=?)""", (stream, key)).fetchone()


def _opening(conn, stream, key):
    return conn.execute("SELECT * FROM v2_home_discussions WHERE stream_id=? AND input_id=?", (stream, key)).fetchone()


def _desk(conn):
    authority = effective(conn, configured(conn))
    if authority["source"] == "binding" and authority["holder_generation"]:
        return dict(stream_id=authority["holder_stream_id"], session_generation=authority["holder_generation"])


def _binding(row):
    return dict(stream_id=row["target"], generation=row["target_generation"])


def _ready(conn, row):
    if not row or not row["thread_id"]:
        return False
    item = thread_registry._show(conn, row["stream_id"], row["thread_id"])
    thread_chat.advertise(conn, item)
    seat = _seat_conn(conn, row["target"])
    assignment = thread_leads.current_assignment(conn, row["thread_id"])
    return (assignment and assignment["assignment_sequence"] == row["assignment_sequence"]
            and item.get("chat") == _binding(row) and seat and seat.get("role") == "planner"
            and seat["created_at"] == row["birth"])


def _first(conn, row, *, claim=False, event=None):
    # A paste may precede its transcript. At the pane, ignore later claims
    # still waiting for input but honor any other armed submission of this birth.
    from retention import DELIVERY_PROOF_TARGET, DELIVERY_PROOF_VALID
    stream, generation, birth = row["target"], row["target_generation"], row["birth"]
    if event is None and tags.history_query(conn, f"""SELECT 1 FROM {tags.RECEIPT_TABLE}
            WHERE to_stream_id=? AND request_id<>?
            AND (? OR json_type(meta_json,'$._input_proof') IS NOT NULL)
            AND (json_type(meta_json,'$._input_proof') IS NULL
                 OR json_extract(meta_json,'$._input_proof.proof_generation')=?
                 AND json_extract(meta_json,'$._input_proof.proof_session_created_at')=?) LIMIT 1""",
            (stream, row["send_key"], claim, generation, birth), receipt_stream=stream).fetchone():
        return False
    # A tell reserves its possible input before the paste and records it after, with no receipt row.
    if event is None and conn.execute(f"""SELECT 1 FROM v2_tell_deliveries
            WHERE {DELIVERY_PROOF_VALID} AND {DELIVERY_PROOF_TARGET}=?
            AND coalesce(json_extract(reply,'$.delivery.proof_generation'),
                         json_extract(reply,'$.delivery.notification_answer_generation'))=?
            AND coalesce(json_extract(reply,'$.delivery.proof_session_created_at'),?)=?
            AND coalesce(json_extract(reply,'$.delivery.front_desk_no_input'),0)=0 LIMIT 1""",
            (stream, generation, birth, birth)).fetchone():
        return False
    archived = tags.archived_event_table(conn)
    for table in ["main.session_event_tail"] + ([archived] if archived else []):
        if conn.execute(f"""SELECT 1 FROM {table} WHERE stream_id=? AND session_created_at=?
                AND (? IS NULL OR event_id<?) AND json_extract(event_json,'$.kind') IN ('USER','TELL') LIMIT 1""",
                        (stream, row["birth"], event, event)).fetchone():
            return False
    return True


def _confirmed(conn, row):
    import thread_filing
    if not row["target"]:
        return None
    stream = row["target"]
    for receipt in reversed(tags.receipt_rows(conn, row["send_key"], stream).fetchall()):
        meta = json.loads(receipt["meta_json"])
        proof = meta.get("_input_proof", {})
        if (not tags.direct_receipt(receipt) or not receipt["submission_confirmed"]
                or receipt["optimistic_id"] not in (row["send_key"], row["input_id"])
                or meta.get("_home_opening") != row["send_key"]
                or proof.get("proof_generation") != row["target_generation"]
                or proof.get("proof_session_created_at") != row["birth"]
                or (proof.get("proof_state") != "proven" and receipt["reason"] != "provider_queued")):
            continue
        event = thread_filing._proven_input(
            conn, [receipt], stream, tags.archived_event_table(conn))
        if event and _first(conn, row, event=event["event_id"]):
            return receipt, event
    return None


def require_principal(server, principal):
    """Recheck the unscoped author before admitting or exposing an operator message."""
    if not isinstance(principal, str) or not principal.startswith("operator:"):
        raise ValueError("home_discussion_grant_missing")
    try:
        record = server.operator_credential_registry.load().credentials[principal.removeprefix("operator:")]
        if record.get("revoked_at") or record.get("scope"):
            raise ValueError("home_discussion_grant_revoked")
    except (AttributeError, KeyError, OSError) as exc:
        raise ValueError("home_discussion_grant_missing") from exc


def _selection_for_launch(conn, server, stream, key, dispatch, actor, generation, revision=None, *, owner=True):
    from store_routing import _classification_owner_conn, _member_finalized_conn
    if _desk(conn) != dict(stream_id=actor, session_generation=generation):
        raise ValueError("home_discussion_unauthorized")
    if owner:
        _classification_owner_conn(conn, stream, dispatch, actor, generation)
    saved = _opening(conn, stream, key)
    if (not saved or saved["dispatch_id"] != dispatch or saved["stopped"] or saved["completed_at"]
            or _member_finalized_conn(conn, stream, key)):
        raise ValueError("home_discussion_not_pending")
    automatic = saved["mode"] == "auto"
    if automatic:
        import home_handover
        if not home_handover.active(conn, stream, key):
            raise ValueError("home_discussion_not_pending")
        entry = json.loads(saved["selection_json"])
        pin, principal, selected = source(conn, stream, key)
    else:
        row = pending(conn, stream, key)
        if not enabled(conn) or not row:
            raise ValueError("home_discussion_not_pending")
        if revision is not None and row["revision"] != revision:
            raise ValueError("assistant_classify_revision_conflict: refresh pending-replies")
        entry = json.loads(row["classification_json"])[key]
        if entry.get("home_decision", {}).get("kind") != "new_discussion":
            raise ValueError("home_discussion_start_required")
        if key not in json.loads(row["first_response_json"]):
            raise ValueError("home_discussion_ack_required: acknowledge the discussion first")
        pin, principal, selected = source(conn, stream, key, entry["home_decision"])
    if pin != entry["source"]:
        raise ValueError("home_decision_source_changed")
    require_principal(server, principal)
    # Only automatic Home openings prefer the verified primary's launcher.
    # A saved route wins. The claimed choice below must still match at launch.
    primary = _seat_conn(conn, actor) if automatic else None
    preferred = primary.get("provider") if primary and primary["session_generation"] == generation else None
    choice = {"home_decision": entry["home_decision"], "source": pin,
              "planner": entry["home_decision"].get("agent") or tags.setting(conn, tags.PLANNER, planner_provider=preferred)}
    if revision is None and saved["claimed_at"]:
        prior = json.loads(saved["selection_json"])
        if automatic:
            # The private line can change between delivery and registration on an update.
            prior.pop("context", None)
            if not owner and not entry["home_decision"].get("agent"):
                # Only registering the claimed target. A new default applies to future launches.
                choice["planner"] = prior["planner"]
        if prior != choice:
            raise ValueError("home_discussion_authority_changed")
    return choice, principal, selected


def check_launch(conn, server, msg):
    """Recheck the private service instruction at physical spawn admission."""
    auth = msg["_auth_context"]
    row = _opening(conn, auth["home_stream"], auth["home_input"])
    if (not row or not row["claimed_at"] or row["target"] or msg.get("visibility") != "hidden"
            or row["desk"] != msg.get("parent_stream_id") or msg.get("role") != "planner"
            or msg.get("idempotency_key") != row["send_key"].replace("home-input-", "home-chat-")):
        raise ValueError("home_discussion_authority_changed")
    if row["mode"] == "auto":
        import home_handover
        home_handover.require_delivery_window(conn, row["stream_id"], row["input_id"])
    choice, _, _ = _selection_for_launch(conn, server, row["stream_id"], row["input_id"],
                                       auth["home_dispatch"], row["desk"], row["generation"])
    route = "/".join(str(msg[k]) for k in ("provider", "model", "effort", "account") if msg.get(k))
    if choice["planner"] != route:
        raise ValueError("home_discussion_planner_unavailable")
    return True


def _send_key(stream, key):
    return "home-input-" + hashlib.sha256(json.dumps([stream, key]).encode()).hexdigest()


def prepare_auto(conn, stream, key, title, lane=None, agent=None):
    """Pin the whole operator message in the same transaction as its places."""
    title = thread_registry._title(_line(title))
    pin, _, _ = source(conn, stream, key)
    decision = {"title": title, "lane": lane, "agent": agent}
    entry = {"home_decision": {k: v for k, v in decision.items() if v}, "source": pin}
    send_key = _send_key(stream, key)
    conn.execute(f"""INSERT INTO v2_home_discussions(stream_id,input_id,dispatch_id,send_key,mode,selection_json)
        SELECT stream_id,input_identity,dispatch_id,?,'auto',? FROM {tags.ROUTE_TABLE}
        WHERE stream_id=? AND input_identity=? ON CONFLICT(stream_id,input_id) DO NOTHING""",
                 (send_key, json.dumps(entry), stream, key))
    saved = _opening(conn, stream, key)
    if not saved or saved["mode"] != "auto" or saved["send_key"] != send_key:
        raise ValueError("home_discussion_authority_changed")
    prior = json.loads(saved["selection_json"])
    if any(prior.get(k) != v for k, v in entry.items()):
        raise ValueError("home_discussion_authority_changed")
    return send_key


def sync(conn, stream, entries):
    """Called in the same transaction as initial classification or unanswered correction."""
    for key, entry in entries.items():
        decision = entry.get("home_decision")
        if not decision:
            continue
        if decision["kind"] != "new_discussion":
            if conn.execute("""DELETE FROM v2_home_discussions WHERE stream_id=? AND input_id=?
                    AND mode<>'auto' AND claimed_at IS NULL AND stopped IS NULL""", (stream, key)).rowcount:
                import thread_home_route
                thread_home_route.withdraw_issue_posts(conn, stream, key)
            continue
        conn.execute(f"""INSERT INTO v2_home_discussions(stream_id,input_id,dispatch_id,send_key,mode)
            SELECT stream_id,input_identity,dispatch_id,?,? FROM {tags.ROUTE_TABLE}
            WHERE stream_id=? AND input_identity=? ON CONFLICT(stream_id,input_id) DO NOTHING""",
                     (_send_key(stream, key), tags.setting(conn, tags.HOME_DISCUSSIONS), stream, key))


def _answer(conn, row):
    """Credit the opening only when it is the sole human input to the first final."""
    import thread_filing
    from thread_turn_boundary import input_window
    from thread_native import body_hash, _machine_input
    proven = _confirmed(conn, row)
    if not proven or proven[0]["receipt_id"] != row["receipt_id"] or not _ready(conn, row):
        return None
    _, event = proven
    transcript = json.loads(event["event_json"]).get("raw", {}).get("source_session_identity")
    if not transcript:
        return None
    archived = tags.archived_event_table(conn)
    candidate = thread_filing.first_native_final(conn, event, archived)
    if candidate is None:
        return None
    # A next final is a candidate. The shared writer decides which inputs it covers.
    if not conn.execute("""SELECT 1 FROM v2_thread_native_members m
            JOIN v2_thread_native_finals f ON m.event_id=f.event_id AND m.stream=f.stream
            WHERE m.stream=? AND m.request_id=? AND m.receipt_id=? AND m.source_event=? AND m.source_hash=?
            AND f.thread_id=? AND f.generation=? AND f.event_id=? AND f.event_hash=?""",
            (row["target"], row["send_key"], row["receipt_id"], event["event_id"], body_hash(event),
             row["thread_id"], row["target_generation"], candidate["event_id"], body_hash(candidate))).fetchone():
        return None
    final = json.loads(candidate["event_json"])
    window = input_window(conn, row["target"], row["birth"], final=candidate)
    if not window or window[0][0]["event_id"] != event["event_id"]:
        return None
    if any(not _machine_input(conn, json.loads(r["event_json"]), r["event_id"]) for r in window[0][1:]):
        return None
    if final["raw"].get("source_session_identity") != transcript or not final.get("text", "").strip():
        return None
    return f'From the planner · [Open thread](/next/?thread={row["thread_id"]})\n\n{final["text"].strip()}'


def check_final(conn, stream, members, payload):
    if not enabled(conn):
        return
    for key in members:
        row = _opening(conn, stream, key)
        if not row or row["mode"] == "auto" or row["stopped"] or _launch_lost(row) or _planner_out(conn, row) or _opening_lost(conn, row):
            continue  # Without a planner to wait for, the desk opens a chat by hand and answers itself.
        if row["completed_at"]:
            # Its one credited final answered it. Same-key replay returns before this guard.
            raise ValueError("home_discussion_completed")
        saved = pending(conn, stream, key)
        if not saved or key not in json.loads(saved["first_response_json"]):
            raise ValueError("home_discussion_ack_required")
        if not row["receipt_id"]:
            raise ValueError("home_discussion_open_required")
        expected = _answer(conn, row)
        if (not expected or len(members) != 1 or payload.get("publish_kind") != "prose"
                or payload.get("message") != expected or payload.get("response_state") != "final"):
            raise ValueError("home_discussion_answer_required")
        # Same writer transaction as the exact final, including publication rollback.
        conn.execute("UPDATE v2_home_discussions SET completed_at=? WHERE send_key=?",
                     (tags.timestamp(), row["send_key"]))


def switched_off(conn, stream):
    conn.execute("""UPDATE v2_home_discussions SET stopped='disabled'
        WHERE stream_id=? AND mode<>'auto' AND stopped IS NULL AND completed_at IS NULL""", (stream,))


def _staged(conn, row):
    seat = _seat_conn(conn, row["target"])
    desks = (row["desk"], (_desk(conn) or {}).get("stream_id"))  # The children of a desk move with it.
    if (not seat or seat["session_generation"] != row["target_generation"]
            or seat["created_at"] != row["birth"] or seat["visibility"] != "hidden"
            or seat["role"] != "planner" or seat["parent_stream_id"] not in desks
            or not thread_leads.seat_active(conn, row["target"], row["target_generation"])):
        raise ValueError("home_discussion_planner_unavailable")


def _expose(conn, ledger, row, actor, generation):
    """Publish the original receipt and the new Chat together, even if filing advanced."""
    from thread_public_append import record_public_open

    proven = _confirmed(conn, row)
    if not proven:
        raise ValueError("home_discussion_delivery_unconfirmed")
    receipt, _ = proven
    _staged(conn, row)
    target = row["target"]
    host, _, name = target.partition(":")
    conn.execute("UPDATE sessions SET visibility='default' WHERE host=? AND session_name=?", (host, name))
    thread_turns.release_staging(conn, target, row["birth"])
    token = row["send_key"].replace("home-input-", "home-chat-")
    session = dict(stream_id=target, session_generation=row["target_generation"])
    decision = json.loads(row["selection_json"])["home_decision"]
    # The current desk registers the Chat; the planner keeps its original parent.
    bound = thread_chat.bind_ready(conn, ledger, actor, generation, token, session, title=decision["title"])
    identity = bound["thread_id"]
    record_public_open(conn, row["stream_id"], identity, actor, generation)
    # A lane that has closed since the decision is no place. The thread is then named as one without a lane.
    lane = decision.get("lane")
    if lane in [item["lane_id"] for item in organization.lane_choices(conn, row["stream_id"])]:
        organization.file_home_lane(conn, ledger, dict(thread_id=identity, filing_mode="home_lane_v1", expected_filing=0,
                                                       home_lane=lane), actor, generation, role="desk")
    entry = tags.direct_message_entry(conn, receipt)
    if not entry or tags.live_tags(conn, entry.subject):
        raise ValueError("home_discussion_opening_conflict")
    tags.add_tags(conn, entry, [("thread", identity)], origin="default")
    conn.execute("""INSERT INTO v2_thread_filing_state
        (source,subject_stream,subject_id,happened_at,reply_state) VALUES ('reply',?,?,?,'waiting')""",
                 (target, row["send_key"], entry.happened_at))
    assignment = thread_leads.current_assignment(conn, identity)
    conn.execute("""UPDATE v2_home_discussions SET thread_id=?,receipt_id=?,assignment_sequence=?,failure=NULL
                     WHERE send_key=?""", (identity, receipt["receipt_id"], assignment["assignment_sequence"], row["send_key"]))
    if not _ready(conn, _opening(conn, row["stream_id"], row["input_id"])):
        raise ValueError("home_discussion_planner_unavailable")
    return _result(_opening(conn, row["stream_id"], row["input_id"]))


def _result(row):
    if not row["receipt_id"]:
        raise ValueError("home_discussion_delivery_unconfirmed")
    return {"type": "assistant.open-discussion.ok", "thread_id": row["thread_id"],
            "chat": _binding(row), "receipt_id": row["receipt_id"], "link": "/next/?thread=" + row["thread_id"]}


async def _write(ledger, operation):
    def transaction(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return operation(conn)
    return await ledger.write(transaction, settle_on_cancel=True)


def _launch_lost(row):
    """The key belongs to a planner that no repeat can take over: another desk's, or one that is gone."""
    return not row["target"] and row["failure"] in ("launch: idempotency_key_conflict", "launch: replayed_stream_dead")


def _opening_lost(conn, row):
    """The planner started, but nothing proves that it got its first turn. No repeat sends it again. A late proof ends this."""
    return bool(row["target"] and not row["receipt_id"] and row["failure"]
                and row["failure"].startswith(("staging", "opening")) and not _confirmed(conn, row))


def _planner_out(conn, row):
    """Why no repeat can register this planner, not even after a proven turn: it was stopped or closed before its Chat."""
    if not row["target"] or row["receipt_id"]:
        return None
    stop = agent_stop.current(conn, row["target"])
    if stop and stop["stop_cause"] == agent_stop.REFUSAL:
        return "planner_refused"
    active = thread_leads.seat_active(conn, row["target"], row["target_generation"])
    return "planner_unavailable" if stop or not active else None


def _launch_ended(row):
    """The launch is over and named no planner. Its key finds a seat it may still have made."""
    return bool(row["failure"]) and not row["target"] and not row["stopped"] and not _launch_lost(row)


def _failure(step, exc):
    """The step and the service's own code, never free text."""
    code = getattr(exc, "code", None) or (str(exc).partition(":")[0] if isinstance(exc, ValueError) else "")
    return f"{step}: {code}" if re.fullmatch(r"[a-z][a-z0-9_]{0,80}", str(code)) else step


async def open_chat(composite, msg, dispatch, actor, generation):
    """A committed claim can lead to one physical launch, even after a lost reply or a repeat."""
    ledger, stream = composite.thread_ledger, composite.config.stream_id
    revision = msg.get("expected_revision")
    fields = {"type", "request_id", "dispatch_id", "composite_stream_id", "expected_revision",
              "msg_id", "client", "withdraw", "reason"}
    if (type(revision) is not int or revision < 1
            or any(not k.startswith("_") and k not in fields for k in msg)
            or ("withdraw" in msg) != ("reason" in msg)):
        raise ValueError("home_discussion_request_invalid")
    return await _open(ledger, stream, msg, dispatch, actor, generation, revision)


async def open_auto(ledger, stream, key):
    """Drain one previously admitted place. A missing receipt is never a reason to paste again."""
    return await _open(ledger, stream, {}, auto_key=key)


async def _open(ledger, stream, msg, dispatch=None, actor=None, generation=None, revision=None, *, auto_key=None):
    from _shared.spawn_profiles import CATALOG_VERSION
    if not await ledger.wait_ready():
        raise ValueError("thread_ledger_unavailable")
    server = ledger.server

    def claim(conn):
        nonlocal dispatch, actor, generation
        desk = _desk(conn)
        if auto_key is not None:
            row = _opening(conn, stream, auto_key)
            if not row or row["mode"] != "auto":
                raise ValueError("home_discussion_not_pending")
            if not desk:
                raise ValueError("home_discussion_unauthorized")
            dispatch, actor, generation = row["dispatch_id"], desk["stream_id"], desk["session_generation"]
        else:
            if desk != dict(stream_id=actor, session_generation=generation):
                raise ValueError("home_discussion_unauthorized")
            row = conn.execute("SELECT * FROM v2_home_discussions WHERE stream_id=? AND dispatch_id=? AND mode<>'auto'",
                               (stream, dispatch)).fetchone()
        if not row:
            raise ValueError("home_discussion_not_pending")
        key = row["input_id"]
        if "withdraw" in msg:
            return _withdraw(conn, row, revision, msg)
        if row["claimed_at"] and (auto_key is not None or not _launch_ended(row)):
            if row["stopped"] and not row["receipt_id"]:
                if auto_key is not None:
                    raise ValueError("home_discussion_not_pending")
                # Evidence only. A stopped claim never resumes its effects.
                return {"type": "assistant.open-discussion.ok", "stopped": row["stopped"], "failure": row["failure"]}
            if row["receipt_id"]:
                return _result(row)
            if not _confirmed(conn, row):
                return None if auto_key is not None else _result(row)
            # Only finish registration of an already proven native turn.
            # A readback must never spawn or inject a second time.
            return _binding(row)
        if auto_key is not None:
            import home_handover
            home_handover.require_delivery_window(conn, stream, key)
        selection = _selection_for_launch(conn, server, stream, key, dispatch, actor, generation, revision)
        saved_choice = selection[0]
        if auto_key is not None:
            # Keep the original private line in the claim, outside the authority tuple.
            saved_choice = dict(saved_choice, context=home_handover.context(conn, stream, key))
        conn.execute("""UPDATE v2_home_discussions SET desk=?,generation=?,claimed_at=?,selection_json=?,failure=NULL
            WHERE send_key=?""", (actor, generation, tags.timestamp(), json.dumps(saved_choice), row["send_key"]))
        return key, row["send_key"], selection, saved_choice.get("context", "")

    reserved = await _write(ledger, claim)
    if reserved is None:
        return None
    if isinstance(reserved, dict):
        if "generation" not in reserved:
            return reserved

        def reconcile(conn):
            row = conn.execute("SELECT * FROM v2_home_discussions WHERE stream_id=? AND dispatch_id=?",
                               (stream, dispatch)).fetchone()
            if row["receipt_id"]:
                return _result(row)
            # A successor desk finishes the same proven turn. It never launches or sends.
            if _binding(row) != reserved:
                raise ValueError("home_discussion_authority_changed")
            # The claim's pass owner authorized the effects. Any current desk may finish their proof.
            _selection_for_launch(conn, server, stream, row["input_id"], dispatch, actor, generation, owner=False)
            return _expose(conn, ledger, row, actor, generation)

        return await server.sessions.expose_chat(reserved["stream_id"], lambda: _write(ledger, reconcile))
    key, send_key, chosen, context = reserved
    choice, principal, (body, attachments, voice) = chosen
    token = send_key.replace("home-input-", "home-chat-")

    def current(conn):
        if _selection_for_launch(conn, server, stream, key, dispatch, actor, generation) != chosen:
            raise ValueError("home_discussion_authority_changed")
        return _opening(conn, stream, key)

    def stage(conn):
        current(conn)
        seat = _seat_conn(conn, session["stream_id"])
        if not seat:
            raise ValueError("home_discussion_planner_unavailable")
        conn.execute("""UPDATE v2_home_discussions SET target=?,target_generation=?,birth=? WHERE send_key=?""",
                     (session["stream_id"], session["session_generation"], seat["created_at"], send_key))
        _staged(conn, _opening(conn, stream, key))

    def guard(conn, target, request, *, claim=False):
        if auto_key is not None:
            import home_handover
            home_handover.require_delivery_window(conn, stream, key)
        opening = current(conn)
        _staged(conn, opening)
        if target != opening["target"] or request != send_key or not _first(conn, opening, claim=claim):
            raise ValueError("home_discussion_opening_blocked")

    step = "launch"
    try:
        if attachments:
            await server._validate_assistant_input_attachments(attachments)
        # The exact configured route. Spawn admission resolves its profile and account.
        provider, model, effort, *account = choice["planner"].split("/")
        choices = dict(host=server.local_host, provider=provider, model=model, effort=effort, role="planner",
                       catalog_version=CATALOG_VERSION, resolution_source="explicit_override",
                       parent_stream_id=actor, visibility="hidden", self_close_on_completion=False)
        if account:
            choices["account"] = account[0]
        grant = dict(service_authenticated=True, service_actor="daemon:home-discussion",
                     home_stream=stream, home_input=key, home_dispatch=dispatch)
        session = await thread_chat.launch(ledger, choices, grant, token)
        step = "staging"
        await _write(ledger, stage)
        step = "opening"
        # The principal is the author of this exact, server-resolved selection.
        # This internal call has no operator credential or operator privileges.
        sent = await server.comms.send(dict(to_stream_id=session["stream_id"], request_id=send_key, optimistic_id=send_key,
            text=body, attachments=attachments, meta={"voice": voice} if voice else {},
            _auth_context=dict(service_authenticated=True, operator_principal=principal,
                               home_opening=(guard, send_key), home_context=context)))
        reason = str(sent.get("reason") or "")
        if sent.get("delivery") == "not_landed" and reason.startswith("home_discussion_"):
            # The pane guard refused before paste-buffer. Nothing reached the planner.
            raise ValueError(reason)
        return await server.sessions.expose_chat(
            session["stream_id"], lambda: _write(ledger, lambda conn: _expose(conn, ledger, current(conn), actor, generation)))
    except (Exception, asyncio.CancelledError) as exc:
        failure = _failure(step, exc)

        def failed(conn):
            conn.execute("""UPDATE v2_home_discussions SET failure=? WHERE send_key=? AND receipt_id IS NULL""",
                         (failure, send_key))
        await _write(ledger, failed)
        if auto_key is not None and isinstance(exc, ValueError) and str(exc) == "home_discussion_delivery_unconfirmed":
            return None
        raise


def _withdraw(conn, row, revision, msg):
    """Post-ack withdrawal needs a later operator correction in this Home."""
    stream, key = row["stream_id"], row["input_id"]
    evidence = {"reference": msg["withdraw"], "reason": _line(msg["reason"]), "revision": revision}
    result = {"type": "assistant.open-discussion.ok", "withdrawn": True}
    if row["withdrawal"] and json.loads(row["withdrawal"]) == evidence:
        return result
    saved = pending(conn, stream, key)
    if not saved or saved["revision"] != revision or row["stopped"] or row["completed_at"]:
        raise ValueError("assistant_classify_revision_conflict")
    if key not in json.loads(saved["first_response_json"]):
        raise ValueError("home_discussion_ack_required")
    reference = msg["withdraw"]
    if not isinstance(reference, str) or not reference.startswith("message:"):
        raise ValueError("home_decision_reference_invalid")
    later = reference.removeprefix("message:")
    _reference(conn, stream, later, "message:" + key)
    if not thread_home._input_proof(conn, stream, later):
        raise ValueError("home_decision_source_unverified")
    conn.execute("UPDATE v2_home_discussions SET stopped='withdrawn',withdrawal=? WHERE send_key=?",
                 (json.dumps(evidence), row["send_key"]))
    return result


def _missing(conn, row):
    if not row["claimed_at"]:
        saved = pending(conn, row["stream_id"], row["input_id"])
        # The ordinary reply set's acknowledgment comes first. A start before it always fails.
        if not saved or row["input_id"] not in json.loads(saved["first_response_json"]):
            return "acknowledgment"
        return "start"
    if not row["target"]:
        return "planner"
    if not row["receipt_id"]:
        return "opening"
    if not _ready(conn, row):
        return "lead"
    return "linked_final" if _answer(conn, row) else "answer"


def lookup(conn, stream, actor, generation, dispatch):
    """Look up only the active desk's evidence, independently of pass ownership."""
    if _desk(conn) != dict(stream_id=actor, session_generation=generation):
        return {}
    result = []
    for row in conn.execute("""SELECT * FROM v2_home_discussions WHERE stream_id=? AND dispatch_id=?
            AND mode<>'auto' AND stopped IS NULL AND completed_at IS NULL""", (stream, dispatch)):
        saved = pending(conn, stream, row["input_id"])
        if not saved:
            continue
        missing = _missing(conn, row)
        item = dict(input_id=row["input_id"], dispatch_id=row["dispatch_id"], revision=saved["revision"],
                    missing=missing, thread_id=row["thread_id"], receipt_id=row["receipt_id"],
                    failure=row["failure"])
        command = (f"agent-orch assistant open-discussion --dispatch-id {dispatch} "
                   f"--expected-revision {saved['revision']}")
        if missing == "acknowledgment":
            import thread_home_route
            from assistant_thread_origins import _accessible
            about = thread_home_route.ids_of(conn, stream, row["input_id"])
            for identity in about:
                if (not _accessible(conn, stream, identity)
                        or thread_home_route.issue_answered(conn, stream, row["input_id"], identity)):
                    continue
                thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
                assigned = thread_home_route.has_issue_post(conn, stream, row["input_id"], identity)
                item.setdefault("acknowledge_threads" if assigned else "answer_here_threads", []).append(thread["title"])
            if item.get("answer_here_threads"):
                item["instruction"] = ("Answer the parts for answer_here_threads yourself in the acknowledgment. "
                                       "Do not promise a lead reply for those threads.")
        if missing == "linked_final":
            item["final_message"] = _answer(conn, row)
        elif out := _planner_out(conn, row):
            item["blocked"] = out
            if out == "planner_refused":
                item["instruction"] = NO_OTHER_AGENT
        elif missing == "opening" and _confirmed(conn, row):
            # Delivery was proven after the reply was lost. This readback only registers the same claim.
            item["command"] = command
        elif _launch_lost(row):
            item["blocked"] = "launch_lost"
        elif _opening_lost(conn, row):
            item["blocked"] = "opening_lost"
        elif missing == "start" or _launch_ended(row):
            from store_routing import _classification_owner_conn
            try:
                _classification_owner_conn(conn, stream, dispatch, actor, generation)
            except ValueError:
                # Only the pass owner or its transfer successor may claim. Never offer an unusable start.
                item["blocked"] = "owner_unavailable"
            else:
                item["command"] = command
        result.append(item)
    return {"home_handoffs": result} if result else {}
