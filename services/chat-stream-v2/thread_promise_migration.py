"""Private, desk-only adoption in the existing serialized owed writer.

The preview digest covers the complete inventory, not just the rows to import.
A separately authorized apply repeats the preview inside BEGIN IMMEDIATE.
Neither path publishes or schedules anything.
"""
import hashlib
import json

import assistant_owed as owed
import owed_links
import thread_promises as promises


def verified_desk(conn, ledger, stream, home, desk):
    try:
        from thread_home import handler
    except ImportError:
        return False
    return bool(ledger and ledger.store._strict_publication_state_conn(conn, stream)["enabled"] and handler(conn, ledger, stream, home) ==
                {"stream_id": desk["stream_id"], "generation": desk["generation"]})


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def receipt(conn, stream, key):
    if not isinstance(key, str) or not key:
        raise ValueError("missing_publication")
    row = owed.publication(conn, stream, key)
    payload = json.loads(row["canonical_payload_json"])
    ids = owed.publication_inputs(conn, stream, key)
    thread = promises.home(conn, stream, payload.get("thread_id"), ids)
    if not thread and not ids and payload.get("thread_id") and not row["dispatch_id"]:
        # Fresh proactive writes require the canonical home. For a saved proactive
        # note, the protected history index can also prove this exact earlier event.
        from thread_home import history_publications
        identity = "publication:" + key
        if history_publications(conn, stream, [identity]).get(identity) == row["event_id"]:
            owner = conn.execute("""SELECT thread_id FROM v2_assistant_home_threads
                WHERE stream_id=? AND canonical=1""", (stream,)).fetchone()
            if owner:
                thread = promises.home(conn, stream, owner[0])
    if not thread or payload.get("publish_kind") != "prose":
        raise ValueError("unverified_publication")
    return row, payload, thread, ids


def validate(conn, stream, item, entry):
    required = {"opening", "publication", "due", "thread_id"}
    if not isinstance(entry, dict) or set(entry) - {"candidates"} != required:
        raise ValueError("incomplete")
    candidates = entry.get("candidates", {})
    if not isinstance(candidates, dict) or any(
            not isinstance(value, str) or not value or len(value) > 512 or value != value.strip()
            for value in candidates.values()):
        raise ValueError("invalid_candidates")
    links = owed_links.links(conn, item["owed_id"])
    work = owed_links.work_row(conn, item["owed_id"])
    if (work and work["commitment"] == "work" or item["spec_id"]) and not links:
        raise ValueError("unverified_work_requirement")
    shipped = {r["spec_id"] for r in links if r["requirement"] == "shipped"}
    if candidates.keys() != shipped:
        raise ValueError("invalid_candidates")
    source, _, thread, ids = receipt(conn, stream, entry["opening"])
    if item["opened_by"] and item["opened_by"] != entry["opening"]:
        raise ValueError("wrong_opening")
    if item["source_kind"] == "publication":
        if owed.publication(conn, stream, item["source_id"])["event_id"] != source["event_id"]:
            raise ValueError("wrong_source")
    elif item["source_id"] not in ids or not set(json.loads(item["source_ids"])).issubset(ids):
        raise ValueError("wrong_input")
    visible, payload, dest, _ = receipt(conn, stream, entry["publication"])
    if dest != thread or dest != entry["thread_id"] or visible["event_id"] < source["event_id"]:
        raise ValueError("wrong_destination")
    when = promises.checkin(entry["due"], visible["created_at"])
    if not when or entry["due"].startswith("+") or item["due_at"] and item["due_at"] != when:
        raise ValueError("wrong_date")
    message = payload.get("message") or ""
    if visible["event_id"] == source["event_id"]:
        if not item["due_at"] or entry["due"] not in message:
            raise ValueError("uncommunicated_time")
    elif f"{item['owed_id']} {entry['due']}" not in (line.strip() for line in message.splitlines()):
        raise ValueError("ambiguous_date")
    # The exact build must already have been identified to this audience.
    if any(f"{item['owed_id']} {spec} {candidate}" not in message.splitlines()
           for spec, candidate in candidates.items()):
        raise ValueError("uncommunicated_candidate")
    return thread, source["event_id"], when, source, visible, candidates


def reconcile(conn, stream, args, auth, desk, now, ledger):
    if (not auth.get("token_verified") or auth.get("operator_authenticated")
            or (auth.get("stream_id"), auth.get("session_generation")) !=
               (desk.get("stream_id"), desk.get("generation"))):
        raise ValueError("assistant_owed_unauthorized")
    if ledger and not ledger.store._strict_publication_state_conn(conn, stream)["enabled"]:
        raise ValueError("thread_promise_strict_publication_required")
    mapping = args.get("mapping", {})
    apply = args.get("apply_digest")
    if not isinstance(mapping, dict):
        raise ValueError("thread_promise_map_invalid")
    prior = promises.cutover(conn, stream)
    if prior:
        saved = json.loads(prior["receipt"])
        if (apply == prior["digest"] and canonical(mapping) == prior["mapping"]
                and args.get("home_thread_id", saved["home_thread_id"]) == saved["home_thread_id"]
                and verified_desk(conn, ledger, stream, saved["home_thread_id"], desk)):
            return saved
        raise ValueError("thread_promise_already_migrated")
    if promises.enabled():
        raise ValueError("thread_promise_pause_required")
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM v2_assistant_owed WHERE stream_id=? ORDER BY owed_id", (stream,))]
    proof = [rows, mapping]
    for table in ("followup", "receipt", "work", "links", "link_events", "link_notices"):
        proof.append([dict(r) for r in conn.execute(f"""SELECT * FROM v2_assistant_owed_{table}
            WHERE owed_id IN (SELECT owed_id FROM v2_assistant_owed WHERE stream_id=?) ORDER BY rowid""",
            (stream,))])
    tasks = {r["owed_id"] for r in proof[2] if r["kind"] == "task"}
    notices = [dict(r) for r in conn.execute("""SELECT notice_id,episode_id,tell_id,recipient_stream_id,metadata,attempts,
        lease_owner,proof_binding,delivered_at,terminal_at FROM v2_outbound_notices
        WHERE source_stream_id=? AND kind='owed_due' ORDER BY notice_id""", (stream,))]
    proof.append(notices)
    pending = [r for r in rows if r["state"] == "open" and r["owed_id"] not in tasks]
    blocked = set(mapping).difference(r["owed_id"] for r in pending)
    accepted = []
    for item in pending:
        oid = item["owed_id"]
        try:
            thread, event, when, source, visible, candidates = validate(conn, stream, item, mapping.get(oid))
        except ValueError:
            blocked.add(oid)
            continue
        proof.append([source, visible])
        marker = item["due_notice_at"]
        for n in notices:
            meta = json.loads(n["metadata"])
            if meta.get("owed_id") != oid and n["episode_id"] != oid:
                continue
            saved = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?", (n["tell_id"],)).fetchone()
            # Include the complete authoritative preimage without returning
            # private delivery text to the preview caller.
            proof.append([n["tell_id"], hashlib.sha256(saved[0].encode()).hexdigest() if saved else None])
            delivery = json.loads(saved[0]).get("delivery") or {} if saved else {}
            status = delivery.get("delivery_status")
            if n["lease_owner"] or (saved and (
                    not meta.get("generation") or delivery.get("notification_answer_generation") != meta["generation"]
                    or delivery.get("to_stream_id") != n["recipient_stream_id"]
                    or delivery.get("tell_id", n["tell_id"]) != n["tell_id"]
                    or status == "not_landed" and n["delivered_at"])):
                blocked.add(oid)
            elif n["delivered_at"] or status == "delivered":
                if n["episode_id"] == oid and not meta.get("followup"):
                    marker = marker or n["delivered_at"] or delivery.get("delivered_at") or now
            elif (saved or n["attempts"] or n["proof_binding"]) and status != "not_landed":
                blocked.add(oid)
        accepted.append((oid, thread, event, when, marker, candidates))
    identity = args.get("home_thread_id") or (accepted[0][1] if accepted else None)
    home = identity if identity and promises.home(conn, stream, identity) == identity else None
    proof.append(home)
    digest = hashlib.sha256(canonical(proof).encode()).hexdigest()
    result = dict(open=len(pending), closed=len(rows)-len(tasks)-len(pending), tasks=len(tasks),
                  blocked=sorted(blocked), digest=digest, home_thread_id=home)
    if apply is None:
        return result
    if not home or apply != digest or blocked or any(r[1] != home for r in accepted):
        raise ValueError("thread_promise_inventory_changed_or_blocked")
    if not promises.writer_settings(conn) or not verified_desk(conn, ledger, stream, home, desk):
        raise ValueError("thread_promise_home_not_ready")
    for oid, thread, event, when, marker, candidates in accepted:
        conn.execute("""INSERT INTO v2_promise_threads
            (owed_id,thread_id,home,revision,opening_event,original_due,current_key,candidates)
            VALUES(?,?,1,1,?,?,?,?)""", (oid, thread, event, when, mapping[oid]["publication"], canonical(candidates)))
        conn.execute("UPDATE v2_assistant_owed SET due_at=?, due_notice_at=? WHERE owed_id=?",
                     (when, marker, oid))
        conn.execute("""UPDATE v2_assistant_owed_followup SET state='paused', next_at=NULL
            WHERE owed_id=? AND kind='promise'""", (oid,))
    result["imported"] = [r[0] for r in accepted]
    conn.execute("INSERT INTO v2_promise_cutovers VALUES(?,?,?,?,?,?,?)",
                 (stream, digest, canonical(mapping), canonical(result), desk["stream_id"], desk["generation"], now))
    return result
