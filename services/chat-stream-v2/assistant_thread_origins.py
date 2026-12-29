"""Optional, read-time directions on the primary assistant's authorized publications and history."""

import hashlib
import json

from _shared.advisor_rule import OPERATOR_ORIGIN
import thread_direct
import thread_home
import thread_home_route
import thread_organization
import thread_record
import thread_registry
import thread_tags as tags


def strip_origins(page):
    """Remove values supplied by any source other than this read."""
    return [
        {**event, "raw": {key: value for key, value in event["raw"].items()
                          if key != "thread_origin"}}
        if isinstance(event.get("raw"), dict) and "thread_origin" in event["raw"] else event
        for event in page
    ]


def _authorized(ledger, stream, auth):
    if (not ledger or not auth or not auth.get("credential_id")
            or not callable(auth.get("current_operator")) or not thread_home._is_primary(ledger, stream)):
        return False
    try:
        thread_record.operator(ledger, auth)
        return True
    except ValueError:
        return False


def _destination(conn, stream, identity, subject=None):
    """Check the same physical registry and ordinary audience used by operator show."""
    if not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity):
        return False
    if subject is not None:
        thread_home.require_ordinary_subject(conn, subject)
    thread_home.require_ordinary(conn, identity)
    thread_registry.require_enabled(conn)
    current = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
    return bool(current and current["state"] in {"open", "parked", "finished"}
                and thread_registry.canonical_thread_id(conn, identity) == identity
                and thread_direct.audience(conn, identity) is None)


def _stored_event(conn, stream, message, sequence, kind):
    row = tags.bound_event(conn, sequence)
    identity = ("assistant-input:" + message if kind == "USER"
                else "assistant-publish:" + message.removeprefix("publication:"))
    if row is None or row["stream_id"] != stream or row["identity"] != identity:
        return None
    event = json.loads(row["event_json"])
    if (event.get("stream_id"), event.get("message_id"), event.get("provider"), event.get("kind")) == (
            stream, message, "composite", kind):
        return event


def _proved_input(conn, stream, message, sequence, *, home=False):
    routes = tags.history_query(conn, f"""SELECT * FROM {tags.ROUTE_TABLE}
        WHERE stream_id=? AND input_identity=? AND event_id=?""", (stream, message, sequence)).fetchall()
    if len(routes) != 1:
        return None
    route = routes[0]
    actor = route["actor_stream_id"]
    admission = json.loads(route["route_json"] or "{}")
    allowed_origins = (OPERATOR_ORIGIN, thread_home.MANDATE_ORIGIN) if home else (OPERATOR_ORIGIN,)
    home_id = admission.get("home_thread_id")
    if (home and (not isinstance(home_id, str) or not tags.THREAD_ID.fullmatch(home_id))
            or not home and home_id is not None):
        return None
    if (route["operator_origin"] not in allowed_origins or tags.operator_entry(route) is None
            or route["routing_state"] != "resolved" or route["delivery_state"] != "landed"
            or not route["dispatch_id"] or admission.get("admission_mode") != "direct_primary"):
        return None
    event = _stored_event(conn, stream, message, sequence, "USER")
    raw = event and event.get("raw")
    if (not isinstance(raw, dict) or raw.get("actor_stream_id") != actor
            or raw.get("assistant_composite") is not True or raw.get("input_identity") != message
            or raw.get("input_request_id") != route["input_request_id"] or event.get("text") != route["body"]):
        return None
    receipts = tags.receipt_rows(conn, route["input_request_id"], stream).fetchall()
    if len(receipts) != 1:
        return None
    receipt = receipts[0]
    if (not receipt["receipt_id"] or not tags.direct_receipt(receipt) or receipt["submission_confirmed"] != 1
            or receipt["actor_stream_id"] != actor or receipt["optimistic_id"] != message):
        return None
    if home:
        proof = thread_home._input_proof(conn, stream, message, history=True)
        if not proof or proof["thread_id"] != home_id:
            return None
        # The original admission episode is created alongside the accepted USER.
        # A later tag or a forged route value cannot make an ordinary input Home.
        if not conn.execute(f"""SELECT 1 FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}
            AND target_kind='thread' AND target_id=? AND origin='admission' AND set_by=?""",
            ("operator_message", stream, message, home_id, actor)).fetchone():
            return None
    return event


def _accessible(conn, stream, identity, subject=None):
    try:
        return _destination(conn, stream, identity, subject)
    except ValueError:
        return False


def _input_origin(conn, stream, message, sequence):
    event = _proved_input(conn, stream, message, sequence)
    if event is not None:
        subject = ("operator_message", stream, message)
        destinations = list(dict.fromkeys(identity for kind, identity in tags.live_tags(conn, subject)
                                         if kind == "thread"))
        visible = [identity for identity in destinations if _accessible(conn, stream, identity, subject)]
        if len(destinations) == 1 and visible:
            return {"direction": "for", "thread_id": visible[0]}, event
    else:
        event = _proved_input(conn, stream, message, sequence, home=True)
        if event is None:
            return None, None
        destinations = linked_ids(conn, stream, message, sequence)
        visible = [identity for identity in destinations if _accessible(conn, stream, identity)]
        import home_handover
        handover = home_handover.read(conn, stream, message)
        if visible:
            origin = {"direction": "for", "thread_ids": visible}
            if len(destinations) == 1:
                origin["thread_id"] = visible[0]
            if handover:
                origin["sent_thread_ids"] = [p["thread_id"] for p in handover["parts"]
                                             if p.get("receipt_id") and p["thread_id"] in visible]
            return origin, event
    return ({"direction": "for", "thread_ids": visible} if visible else None), event


def _input(conn, stream, message, sequence):
    return _input_origin(conn, stream, message, sequence)[0]


def linked_ids(conn, stream, message, sequence):
    row = conn.execute("""SELECT l.thread_ids_json FROM v2_assistant_thread_links l
        CROSS JOIN v2_assistant_thread_link_start s ON s.singleton=1
        WHERE l.stream_id=? AND l.message_id=? AND l.event_id=? AND l.event_id>s.event_id""",
        (stream, message, sequence)).fetchone()
    if row is None:
        return []
    ids = json.loads(row[0])
    if (not isinstance(ids, list) or any(not isinstance(item, str) or not tags.THREAD_ID.fullmatch(item) for item in ids)
            or len(set(ids)) != len(ids)):
        return []
    return ids


def _publication_proof(conn, stream, message, sequence):
    if not message.startswith("publication:"):
        return None
    key = message.removeprefix("publication:")
    row = conn.execute(f"""SELECT * FROM {tags.PUBLICATION_TABLE}
        WHERE stream_id=? AND publication_key=? AND event_id=? AND merged_into_event_id IS NULL""",
                       (stream, key, sequence)).fetchone()
    if row is None:
        return None
    canonical = row["canonical_payload_json"]
    if hashlib.sha256(canonical.encode()).hexdigest() != row["payload_digest"]:
        return None
    payload = json.loads(canonical)
    event = _stored_event(conn, stream, message, sequence, "ASSIST_TEXT")
    raw = event and event.get("raw")
    if (payload.get("composite_stream_id") != stream or not isinstance(raw, dict)
            or raw.get("assistant_composite") is not True
            or not isinstance(raw.get("actor_stream_id"), str) or not raw["actor_stream_id"]
            or event.get("publish_kind") != row["publish_kind"]
            or payload.get("publish_kind") != row["publish_kind"]
            or event.get("text") != payload.get("message")
            or event.get("reply_to_message_id") != row["reply_to_message_id"]
            or raw.get("reply_to_message_id") != row["reply_to_message_id"]
            or payload.get("reply_to_message_id") != row["reply_to_message_id"]
            or raw.get("dispatch_id") != row["dispatch_id"]):
        return None
    return row, payload, event


def _home_publication(conn, stream, message, sequence, proof=None):
    proof = proof or _publication_proof(conn, stream, message, sequence)
    if proof is None:
        return None
    row, payload, event = proof
    # Protected and migrated Home publications already have a proven membership.
    # A legacy Home reply retains its original admitted input and physical group.
    if thread_home.history_publications(conn, stream, [message]).get(message) != sequence:
        parent = row["reply_to_message_id"]
        if (not parent or thread_home._input_source(conn, stream, parent) != payload.get("thread_id")
                or not _home_input_event(conn, stream, parent)):
            return None
    writer = payload.get("published_by")
    if writer is not None:
        raw = event["raw"]
        if (not isinstance(writer, dict) or set(writer) != {"stream_id", "generation"}
                or not all(isinstance(value, str) and value for value in writer.values())
                or raw.get("published_by") != writer or raw.get("actor_stream_id") != writer["stream_id"]):
            return None
    return proof


def _home_input_event(conn, stream, message):
    rows = tags.history_query(conn, f"SELECT event_id FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?",
                              (stream, message)).fetchall()
    if len(rows) == 1 and _proved_input(conn, stream, message, rows[0][0], home=True):
        return rows[0][0]
    return None


def home_event(conn, stream, message):
    """Resolve one original saved Home occurrence, including answered inputs."""
    if message.startswith("publication:"):
        key = message.removeprefix("publication:")
        row = conn.execute(f"SELECT event_id FROM {tags.PUBLICATION_TABLE} WHERE stream_id=? AND publication_key=?",
                           (stream, key)).fetchone()
        if row and _home_publication(conn, stream, message, row[0]):
            return row[0]
    else:
        return _home_input_event(conn, stream, message)
    return None


def _parent(conn, stream, identity, payload, event):
    parent = payload.get("reply_to_message_id")
    if not isinstance(parent, str) or not parent:
        return None
    for record in (payload, event, event["raw"]):
        if "reply_to_message_ids" in record and record["reply_to_message_ids"] != [parent]:
            return None
    sources = tags.history_query(conn, f"SELECT event_id FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?",
                                 (stream, parent)).fetchall()
    if len(sources) != 1:
        return None
    sequence = sources[0][0]
    origin, input_event = _input_origin(conn, stream, parent, sequence)
    if (not origin or identity != origin.get("thread_id") and identity not in origin.get("sent_thread_ids", [])
            or not isinstance(input_event.get("text"), str)):
        return None
    preview = " ".join(input_event["text"].split())
    if not preview and not origin.get("sent_thread_ids"):
        return None
    return {"stream_id": stream, "message_id": parent, "daemon_seq": sequence,
            **({"preview": preview if len(preview) <= 160 else preview[:159] + "…"} if preview else {})}



def _inherited_thread(conn, stream, message, sequence, payload):
    """All recorded members must still prove the same single Home association."""
    anchor = payload.get("reply_to_message_id")
    if not anchor:
        return None
    sources = thread_home_route.answer_sources(conn, stream, message, sequence)
    members = payload.get("reply_to_message_ids", [anchor])
    if (not sources or not isinstance(members, list) or anchor not in members
            or len(sources) != len(members) or {row[0] for row in sources} != set(members)):
        return None
    identity = None
    for parent, event_id in sources:
        if event_id is None:
            return None
        destinations = linked_ids(conn, stream, parent, event_id)
        if (len(destinations) != 1 or identity is not None and destinations[0] != identity
                or not _proved_input(conn, stream, parent, event_id, home=True)):
            return None
        identity = destinations[0]
    return identity


def _publication(conn, stream, message, sequence, *, occurrence=None):
    proof = _publication_proof(conn, stream, message, sequence)
    if proof is None:
        return None
    row, payload, event = proof
    if occurrence is not None and any(occurrence.get(key) != event.get(key)
                                      for key in ("text", "publish_kind", "reply_to_message_id")):
        return None
    identity, writer = payload.get("thread_id"), payload.get("published_by")
    raw = event["raw"]
    if _home_publication(conn, stream, message, sequence, proof):
        if row["publication_key"].startswith(("home-answer-", "home-result-")):
            result = row["publication_key"].startswith("home-result-")
            prefix = "home-result-" if result else "home-answer-"
            import home_handover
            parent = payload.get("reply_to_message_id")
            saved = parent and home_handover.read(conn, stream, parent)
            part = saved and next((p for p in saved["parts"]
                                  if (p.get("result", {}) if result else p).get("event_id") == sequence
                                  and p["state"] == "answered" and p.get("receipt_id")), None)
            if (not part or not writer or writer != {k: part["binding"][k] for k in ("stream_id", "generation")}
                    or row["publication_key"] != prefix + part["request_id"]):
                return None
            identity = part["thread_id"]
            if not _accessible(conn, stream, identity):
                return None
            parent = _parent(conn, stream, identity, payload, event)
            if not parent:
                return None
            return {"direction": "from", "thread_id": identity, "parent": parent, "handover": True}
        ids = linked_ids(conn, stream, message, sequence)
        identity = ids[0] if len(ids) == 1 else _inherited_thread(conn, stream, message, sequence, payload)
        if not identity or not _accessible(conn, stream, identity):
            return None
    else:
        if (not isinstance(writer, dict) or set(writer) != {"stream_id", "generation"}
                or not all(isinstance(value, str) and value for value in writer.values())
                or raw.get("published_by") != writer or raw.get("actor_stream_id") != writer["stream_id"]
                or not isinstance(raw.get("thread"), dict) or raw["thread"].get("id") != identity
                or not _accessible(conn, stream, identity, ("publication", stream, row["publication_key"]))):
            return None
    result = {"direction": "from", "thread_id": identity}
    parent = _parent(conn, stream, identity, payload, event)
    if parent:
        result["parent"] = parent
    return result


def affected_sequences(conn, stream, messages):
    """Scope a withdrawal to the changed inputs, posts and inherited answers."""
    rows = set()
    for message in messages:
        if message.startswith("publication:"):
            row = conn.execute(f"SELECT event_id FROM {tags.PUBLICATION_TABLE} WHERE stream_id=? AND publication_key=?",
                               (stream, message.removeprefix("publication:"))).fetchone()
        else:
            row = tags.history_query(conn, f"SELECT event_id FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?",
                                     (stream, message)).fetchone()
            # A Home answer can inherit its only destination from a group of
            # inputs. Independently addressed publications keep their name.
            rows.update(r[0] for r in conn.execute(f"""
                SELECT p.event_id FROM {tags.PUBLICATION_TABLE} p
                WHERE p.stream_id=? AND p.reply_to_message_id=?
                AND (p.merged_into_event_id IS NOT NULL OR {thread_home.HOME_PUBLICATION})
                AND NOT EXISTS (SELECT 1 FROM v2_assistant_thread_links l
                                WHERE l.stream_id=p.stream_id AND l.event_id=p.event_id
                                AND l.message_id LIKE 'publication:%')""", (stream, message)))
        if not row or not row[0]:
            return None
        rows.add(row[0])
        if len(rows) > 500:
            return None
    return sorted(rows)


def _annotate(conn, stream, page):
    thread_registry.require_enabled(conn)
    result = []
    display = {}
    for event in page:
        identity, sequence = event.get("message_id"), event.get("daemon_seq")
        origin = None
        if (event.get("stream_id") == stream and event.get("provider") == "composite"
                and isinstance(identity, str) and type(sequence) is int and sequence > 0):
            try:
                if event.get("kind") == "USER":
                    origin = _input(conn, stream, identity, sequence)
                    current = origin and thread_home_route.state_of(conn, stream, identity)
                    if current and current["duty"]["state"] and origin.get("thread_id") == current["duty"]["thread_id"]:
                        origin["duty"] = {key: current["duty"][key] for key in ("state", "revision")}
                elif event.get("kind") == "ASSIST_TEXT":
                    origin = _publication(conn, stream, identity, sequence, occurrence=event)
                    if origin:
                        # Only a proven destination can supply a name and edge. Share
                        # its registry lookup within this read, never across readers.
                        key = origin["thread_id"]
                        if key not in display:
                            current = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?",
                                                   (stream, key)).fetchone()
                            filing = thread_organization.filing(conn, key)
                            display[key] = {"title": thread_registry._title(current["title"])}
                            if filing["home_lane"]:
                                display[key]["color_key"] = filing["color_key"]
                        origin.update(display[key])
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
                # Malformed proof invalidates only this occurrence. A storage
                # error instead makes the page's proof incomplete.
                origin = None
        result.append({**event, "raw": {**event["raw"], "thread_origin": origin}}
                      if origin and isinstance(event.get("raw"), dict) else event)
    return result
