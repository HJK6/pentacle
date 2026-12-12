"""Active admission and retained comparison for the staged resolver cutover."""

from dataclasses import asdict, replace
import json

import thread_delivery_resolver as resolver
import thread_subscription as subscriptions
import thread_tags as tags


# The old selector for this admission is retired; it is never computed or credited.
RETIRED = "retired"


def enabled(conn, switch):
    return tags.setting(conn, tags.FILING) == "on" and tags.setting(conn, switch) == "on"


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def default_rows(conn):
    if has_table(conn, subscriptions.TABLE):
        return subscriptions.rows(conn, defaults=True)
    # A store without an initialized thread ledger has no rows; use the rows its seed writes.
    return [{"id": subscriptions._row_id(role, "any", "", kind, detail, True), "role": role, "selector": "any",
             "selector_value": "", "kind": kind, "detail": detail, "timing": timing, "after_position": 0,
             "is_default": 1} for role, kind, detail, timing in resolver.defaults()]


def _admit(conn, surface, subject, decision, **facts):
    """Save a retired-comparator admission; absent ledger tables skip only the saved row."""
    data = {"decision": asdict(decision) if decision else None, "legacy": None, "comparison": RETIRED, **facts}
    if has_table(conn, "v2_thread_filing_state"):
        record(conn, surface, subject, decision, None, comparison=RETIRED, **facts)
    return data


def _key(surface, subject):
    kind, stream, identifier = subject
    return f"delivery_cutover:{surface}:{kind}", stream, identifier


def recorded(conn, surface, subject):
    row = conn.execute(
        """SELECT reply_state FROM v2_thread_filing_state
           WHERE source=? AND subject_stream=? AND subject_id=?""",
        _key(surface, subject),
    ).fetchone()
    return json.loads(row[0]) if row else None


def record(conn, surface, subject, decision, legacy, **facts):
    data = {"decision": asdict(decision) if decision else None, "legacy": legacy, **facts}
    conn.execute(
        """INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,happened_at,reply_state)
           VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING""",
        (*_key(surface, subject), tags.timestamp(), json.dumps(data, sort_keys=True)),
    )
    return data


def subscription(conn, composite, entry, rows, *, lane_id, position, event_id=None):
    # Only the managed kinds and details are subscribable, as the retired selector enforced.
    details = subscriptions.DETAILS.get(entry.kind, ())
    if entry.kind not in subscriptions.DETAILS or (details is not None and entry.detail not in details):
        return
    if recorded(conn, "subscription", entry.subject) is not None:
        return
    desk = resolver.desk_binding(conn, composite)
    owner, led = resolver.lane_owner(conn, lane_id, desk)
    place = entry.pointer.get("placement") or {"lane": lane_id}
    event = resolver.Event(entry.subject, entry.kind, entry.detail, place, entry.author, position)
    if entry.kind == "tell":
        # Reuse the shadow's exact durable address witness. Only the separate
        # desk decision is selected here; the tell has already been delivered.
        from thread_delivery_shadow import _source_witness

        witness = _source_witness(conn, event, entry.pointer, desk)
        event = replace(event, address_rule=witness.address_rule, address=witness.address,
                        recipient_lane_id=entry.pointer.get("recipient_lane_id"))
        if not event.address or event.detail != "blocker":
            record(conn, "subscription", entry.subject, None, None, reason="blocker_unproved", comparison=RETIRED)
            return

    # The managed desk copies apply only to a source on a led lane.
    applicable = rows if led and owner != desk else ()
    decision = next((item for item in resolver.resolve(
        event, applicable, desk=desk, owner=owner, led=led, parent=None,
    ) if item.role == "desk"), None)
    if decision is not None and not subscriptions._timing_available(composite.front_desk_digest, decision.timing):
        # A next-wake copy needs the held digest; without it there is no managed copy, as before.
        record(conn, "subscription", entry.subject, None, None, reason="timing_unavailable", comparison=RETIRED)
        return
    kind, stream, identifier = entry.subject
    key = subscriptions._delivery_id(event_id) if event_id else subscriptions._delivery_id(
        identifier, json.dumps([kind, stream]))
    record(conn, "subscription", entry.subject, decision, None, delivery_id=key if decision else None,
           comparison=RETIRED)
    if decision is not None:
        subscriptions.queue_copy(conn, entry, decision.seat, decision.timing, lane_id=lane_id,
                                  position=position, event_id=event_id, resolved=True)


def report(conn, row, notice_id):
    """Decide a newly accepted terminal report before the watch carrier is queued."""
    from store_work_index import effective_membership_ids_conn
    from store_work_lanes import _session_conn
    from thread_source_events import _report_placement, report_entry

    entry = report_entry(row)
    parent_stream = row.get("to_stream_id")
    session = _session_conn(conn, parent_stream) if parent_stream else None
    parent = (parent_stream, session["session_generation"]) if session and session["session_generation"] else None
    place = _report_placement(conn, row, effective_membership_ids_conn(conn))
    event = resolver.Event(entry.subject, entry.kind, entry.detail, place, entry.author, 0)
    rules = default_rows(conn)
    decisions = resolver.resolve(event, (rule for rule in rules if rule["role"] == "parent"),
                                 desk=None, owner=None, led=False, parent=parent)
    parent_decision = next(iter(decisions), None)
    reason = {"reason": "report_parent_binding_unavailable"} if parent_stream and not parent else {}
    result = _admit(conn, "parent", entry.subject, parent_decision, delivery_id=notice_id, **reason)

    if entry.kind == "failure" and (lane := place.get("lane")):
        from store_lifecycle_authority import configured, front_desk_principal
        from thread_request import delivery_id

        try:
            principal = front_desk_principal(conn, configured(conn))
        except ValueError:
            principal = None
        desk = (principal["stream_id"], principal["session_generation"]) if principal else None
        owner, led = resolver.lane_owner(conn, lane, desk)
        floor = [rule for rule in rules if rule["role"] == "lane_owner"]
        extra = next(iter(resolver.resolve(event, floor, desk=desk, owner=owner, led=led, parent=None)), None)
        if extra and extra.seat != parent:
            identity = delivery_id(entry.subject, extra.role)
            _admit(conn, "report_floor", entry.subject, extra, delivery_id=identity)
            subscriptions.notify(conn, identity, entry.subject, extra.seat,
                                 f"Failure report from {entry.author}\nReport {row['report_id']}\n{entry.text}",
                                 kind="thread_delivery", event=(entry.kind, entry.detail))
    return result


def report_for_announcement(conn, row):
    # A store without the ledger tables saves no admission.
    if not has_table(conn, "v2_thread_filing_state"):
        return None
    return recorded(conn, "parent", ("report", row["from_stream_id"], row["report_id"]))


def report_admission(conn, row):
    """Typed acknowledgment that the selected parent's ready notice is durably queued.

    Only the exact saved decision, its own live outbox row, recipient, generation
    and source earn it. It claims queue custody, never native delivery."""
    subject = ("report", row["from_stream_id"], row["report_id"])
    saved = report_for_announcement(conn, row)
    if not saved or not saved["decision"] or not saved.get("delivery_id"):
        return None
    stream, generation = saved["decision"]["seat"]
    notice = conn.execute("""SELECT * FROM v2_outbound_notices WHERE notice_id=?
        AND (delivered_at IS NOT NULL OR terminal_at IS NULL)""", (saved["delivery_id"],)).fetchone()
    if (notice is None or stream != notice["recipient_stream_id"] or stream != row.get("to_stream_id")
            or json.loads(notice["metadata"] or "{}").get("root_generation") != generation):
        return None
    from thread_source_events import outbound_subjects

    if outbound_subjects(conn, notice) != (subject,):
        return None
    return {"state": "admitted", "report_id": row["report_id"], "notice_id": notice["notice_id"],
            "recipient_stream_id": stream, "recipient_generation": generation, "source": list(subject)}


def lead_timing(conn, timing, digest):
    """Existing held work keeps its reservation. Only new decisions can fall back."""
    if timing != "next_wake":
        return timing, None
    if not enabled(conn, tags.SUBSCRIBER_TIMING):
        return "immediate", "subscriber_timing_off"
    if digest is None or not digest.enabled() or digest.mode == "off":
        return "immediate", "digest_off"
    if digest.mode == "observe":
        return "immediate", "digest_observe"
    return timing, None


def role_binding(conn, lane):
    from store_lifecycle_authority import configured, front_desk_principal

    try:
        principal = front_desk_principal(conn, configured(conn))
    except ValueError:
        principal = None
    desk = (principal["stream_id"], principal["session_generation"]) if principal else None
    return resolver.lane_owner(conn, lane, desk)[0]


def lane_update(conn, composite, entry, lane, position):
    if (entry.detail != "lane_blocked" or not lane or not enabled(conn, tags.SUBSCRIBER_TIMING)
            or recorded(conn, "lane_floor", entry.subject) is not None):
        return
    from thread_request import delivery_id

    desk = resolver.desk_binding(conn, composite)
    owner, led = resolver.lane_owner(conn, lane, desk)
    event = resolver.Event(entry.subject, entry.kind, entry.detail, {"lane": lane}, entry.author, position)
    rules = [row for row in subscriptions.rows(conn, defaults=True) if row["role"] == "lane_owner"]
    selected = next(iter(resolver.resolve(event, rules, desk=desk, owner=owner, led=led, parent=None)), None)
    if selected:
        identity = delivery_id(entry.subject, selected.role)
        record(conn, "lane_floor", entry.subject, selected, None, delivery_id=identity)
        subscriptions.notify(conn, identity, entry.subject, selected.seat,
                             f"Lane blocked in {lane}\n{entry.text}", kind="thread_delivery",
                             event=(entry.kind, entry.detail))


def _record_desk_timing(conn, surface, subject, decision, legacy, **facts):
    # These timing lookups run as standalone writer callbacks. The decision
    # must be committed before Comms starts the next writer transaction.
    with conn:
        record(conn, surface, subject, decision, legacy, **facts)


def desk_notice_timing(conn, row, metadata, desk, old):
    """Resolve only timing for an already addressed, source-backed desk notice."""
    if not enabled(conn, tags.SUBSCRIBER_TIMING) or row["recipient_stream_id"] != desk[0]:
        return None
    from store_work_lanes import _session_conn
    from thread_source_events import _notice, _notice_placement, outbound_subjects

    target = _session_conn(conn, desk[0])
    if not target or target.get("session_generation") != desk[1]:
        return None
    identity = row["notice_id"]
    if row["kind"] == "assistant_lane_ruling_result":
        subjects = outbound_subjects(conn, row)
        if len(subjects) == 1 and subjects[0][0] == "ruling":
            return _desk_ruling_timing(conn, subjects[0], identity, metadata, desk, old)
    pinned = metadata.get("root_generation") or metadata.get("recipient_generation") or metadata.get("owner_generation")
    if pinned and pinned != desk[1]:
        return None
    if row["kind"] == "notification_answer":
        if (metadata.get("schema") == "v2_notification_answer_v1"
                and (metadata.get("producer_stream_id"), metadata.get("producer_session_generation")) == desk
                and (question_id := metadata.get("question_id"))):
            return "immediate", ("answer", "", question_id)
        return None
    if row["kind"] == "report":
        subjects = outbound_subjects(conn, row)
        return ("immediate", subjects[0]) if len(subjects) == 1 else None
    source = _notice(conn, row, metadata)
    if source is None:
        return None
    table_row = conn.execute("SELECT rowid FROM v2_outbound_notices WHERE notice_id=?",
                             (identity,)).fetchone()
    if table_row is None:
        return None
    if saved := recorded(conn, "desk_timing", source.subject):
        decision = saved["decision"]
        return (decision["timing"], source.subject) if decision else None

    from store_work_index import effective_membership_ids_conn

    placement = _notice_placement(conn, source, row, metadata, effective_membership_ids_conn(conn))
    detail = ("error_alert:immediate" if source.detail == "error_alert" and metadata.get("policy_mode") == "immediate"
              else source.detail)
    _, led = resolver.lane_owner(conn, placement.get("lane"), desk)
    event = resolver.Event(source.subject, "notice", detail, placement, "daemon", table_row[0])
    rules = subscriptions.rows(conn) + subscriptions.rows(conn, defaults=True)
    applicable = (rule for rule in rules if rule["role"] == "desk")
    decision = next(iter(resolver.resolve(event, applicable, desk=desk, owner=None, led=led, parent=None)), None)
    _record_desk_timing(conn, "desk_timing", source.subject, decision, (desk, old), delivery_id=identity)
    return (decision.timing, source.subject) if decision else None


def _desk_ruling_timing(conn, subject, identity, metadata, desk, old):
    ruling = conn.execute(f"""SELECT action,ruling,requester_stream_id,requester_generation
        FROM {tags.RULING_TABLE} WHERE ruling_request_id=?""", (subject[2],)).fetchone()
    if ruling is None or tuple(ruling)[2:] != desk or metadata.get("authority_generation") != desk[1]:
        _record_desk_timing(
            conn, "desk_timing", ("notice", "", identity), None, (desk, old),
            delivery_id=identity, reason="ruling_requester_mismatch",
        )
        return None
    if not ruling["ruling"]:
        return None
    if saved := recorded(conn, "desk_timing", subject):
        decision = saved["decision"]
        return (decision["timing"], subject) if decision else None
    event = resolver.Event(subject, "ruling", f"{ruling['action']}:{ruling['ruling']}", {}, "daemon", 0)
    rules = (rule for rule in subscriptions.rows(conn, defaults=True) if rule["role"] == "desk")
    decision = next(iter(resolver.resolve(event, rules, desk=desk, owner=None, led=False, parent=None)), None)
    _record_desk_timing(conn, "desk_timing", subject, decision, (desk, old), delivery_id=identity)
    return (decision.timing, subject) if decision else None


def attachment_allowed(conn, target, generation, attachment):
    """Reject a stale lane-owner offer before the existing input intent is written."""
    for identity in attachment["batch_ids"]:
        row = conn.execute("""SELECT json_extract(metadata,'$.subscriber_lane')
            FROM v2_outbound_notices WHERE notice_id=? AND kind='lane_digest'""", (identity,)).fetchone()
        if row is not None and (lane := row[0]) and role_binding(conn, lane) != (target, generation):
            return False
    return True


def audit(conn, since=None):
    """Read active admissions and their old decisions without relanding anything."""
    clauses = ["source LIKE 'delivery_cutover:%'"]
    args = []
    if since is not None:
        clauses.append("happened_at>=?")
        args.append(since)
    rows = conn.execute(
        "SELECT source,subject_stream,subject_id,reply_state FROM v2_thread_filing_state WHERE "
        + " AND ".join(clauses) + " ORDER BY source,subject_stream,subject_id", args,
    )
    groups = {}
    for key, stream, identifier, raw in rows:
        _, surface, kind = key.split(":", 2)
        group = groups.setdefault(surface, {
            "admitted": 0, "agree": 0, "different": 0, "approved_additions": 0, "retired": 0, "examples": [],
            "abstentions": [], "by_kind": {},
        })
        group["admitted"] += 1
        group["by_kind"][kind] = group["by_kind"].get(kind, 0) + 1
        data = json.loads(raw)
        if data.get("comparison") == RETIRED:
            group["retired"] += 1
            continue
        chosen = data["decision"]
        choice = [chosen["seat"], chosen["timing"]] if chosen else None
        if choice == data["legacy"]:
            group["agree"] += 1
        elif surface in {"lane_floor", "report_floor"} and choice and data["legacy"] is None:
            group["approved_additions"] += 1
        else:
            group["different"] += 1
            if data.get("reason") == "ruling_requester_mismatch":
                group["abstentions"].append({"delivery_id": data["delivery_id"], "reason": data["reason"]})
            if len(group["examples"]) < 10:
                group["examples"].append({"subject": [kind, stream, identifier], **data})
    return groups


def inline_notice_source(message):
    """Read the existing producer type, never a prefix from its message body."""
    from thread_source_events import INLINE_KINDS, INTERNAL_TELL_SOURCES

    from screen_monitor_principal import ACTOR as SCREEN_MONITOR_ACTOR
    from wmi_brief_producer import is_actor as is_wmi_actor

    auth = message.get("_auth_context") or {}
    if auth.get("token_verified") is True or auth.get("operator_authenticated") is True:
        return None
    identity = message.get("_delivery_policy_id")
    if not identity:
        return None
    actor = auth.get("service_actor") if auth.get("service_authenticated") is True else None
    if actor is None and isinstance(message.get("_wmi_brief_ingress_body"), str):
        # The existing composite replay brings this authenticated producer stamp.
        actor = message.get("_service_ingress_actor")
    if actor:
        if actor == SCREEN_MONITOR_ACTOR:
            return "screen_monitor", identity, None
        if is_wmi_actor(actor):
            return "wmi_daily_brief", identity, None
        return None
    producer = message.get("_notice_source")
    if isinstance(producer, dict) and producer.get("detail") in INLINE_KINDS:
        return producer["detail"], identity, producer.get("subject_stream")
    source = INTERNAL_TELL_SOURCES.get(message.get("from_stream_id"))
    if source is not None and identity.startswith(source[1]):
        return source[0], identity, None
    return None


def inline_desk_timing(conn, source, desk, old):
    if not enabled(conn, tags.SUBSCRIBER_TIMING):
        return None
    from store_work_lanes import _session_conn

    target = _session_conn(conn, desk[0])
    if not target or target.get("session_generation") != desk[1]:
        return None
    detail, tell_id, subject_stream = source
    subject = ("notice", "", f"{detail}:{tell_id}")
    if saved := recorded(conn, "inline_timing", subject):
        decision = saved["decision"]
        return (decision["timing"], subject) if decision else None
    if detail == "context_advisory" and subject_stream and subject_stream != desk[0]:
        detail = "context_advisory:other_seat"
    event = resolver.Event(subject, "notice", detail, {}, "daemon", 0)
    rules = (row for row in subscriptions.rows(conn, defaults=True) if row["role"] == "desk")
    decision = next(iter(resolver.resolve(event, rules, desk=desk, owner=None, led=False, parent=None)), None)
    _record_desk_timing(conn, "inline_timing", subject, decision, (desk, old))
    return (decision.timing, subject) if decision else None


def wake_paths(conn, since=None):
    """Count proved batch paths per logical subscriber and retain member counts."""
    where = "AND delivered_at>=?" if since is not None else ""
    args = (since,) if since is not None else ()
    rows = conn.execute(f"""SELECT json_extract(metadata,'$.subscriber_lane') AS lane,
        json_extract(metadata,'$.delivery_path') AS path, count(*) AS batches,
        sum(json_array_length(json_extract(metadata,'$.member_notice_ids'))) AS members
        FROM v2_outbound_notices
        WHERE delivered_at IS NOT NULL AND kind='lane_digest'
          AND json_extract(metadata,'$.front_desk_digest')=1
          AND json_type(metadata,'$.proof_event_id')='integer'
          AND json_extract(metadata,'$.delivery_path') IN ('genuine_wake','deadline') {where}
        GROUP BY lane,path ORDER BY lane,path""", args)
    return [dict(row) | {"role": "lane_owner" if row["lane"] else "desk"} for row in rows]
