"""Active admission and retained comparison for the staged resolver cutover."""

from dataclasses import asdict, replace
import json

import thread_delivery_resolver as resolver
import thread_subscription as subscriptions
import thread_tags as tags


def enabled(conn, switch):
    return tags.setting(conn, tags.FILING) == "on" and tags.setting(conn, switch) == "on"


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
    if entry.kind not in subscriptions.DETAILS or (entry.kind == "tell" and entry.detail != "blocker"):
        return
    if not enabled(conn, tags.SUBSCRIPTION_DELIVERY):
        subscriptions.admit(conn, composite, entry, rows, lane_id=lane_id, position=position, event_id=event_id)
        return
    if recorded(conn, "subscription", entry.subject) is not None:
        return
    old = subscriptions.legacy_decision(conn, composite, entry, rows, lane_id=lane_id, position=position)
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
            record(conn, "subscription", entry.subject, None, old, reason="blocker_unproved")
            return

    # The managed desk copies apply only to a source on a led lane.
    applicable = rows if led and owner != desk else ()
    decision = next((item for item in resolver.resolve(
        event, applicable, desk=desk, owner=owner, led=led, parent=None,
    ) if item.role == "desk"), None)
    kind, stream, identifier = entry.subject
    key = subscriptions._delivery_id(event_id) if event_id else subscriptions._delivery_id(
        identifier, json.dumps([kind, stream]))
    record(conn, "subscription", entry.subject, decision, old, delivery_id=key if decision else None)
    if decision is not None:
        subscriptions.queue_copy(conn, entry, decision.seat, decision.timing, lane_id=lane_id,
                                  position=position, event_id=event_id, resolved=True)


def report(conn, row, notice_id):
    """Decide a newly accepted terminal report before the watch carrier is queued."""
    if not enabled(conn, tags.PARENT_REPORT_DELIVERY):
        return None

    from store_work_index import effective_membership_ids_conn
    from store_work_lanes import _session_conn
    from thread_source_events import _report_placement, report_entry

    entry = report_entry(row)
    parent_stream = row.get("to_stream_id")
    session = _session_conn(conn, parent_stream) if parent_stream else None
    parent = (parent_stream, session["session_generation"]) if session and session["session_generation"] else None
    place = _report_placement(conn, row, effective_membership_ids_conn(conn))
    event = resolver.Event(entry.subject, entry.kind, entry.detail, place, entry.author, 0)
    rules = subscriptions.rows(conn, defaults=True)
    decisions = resolver.resolve(event, (rule for rule in rules if rule["role"] == "parent"),
                                 desk=None, owner=None, led=False, parent=parent)
    parent_decision = next(iter(decisions), None)
    legacy = (parent, "immediate") if parent else None
    result = record(conn, "parent", entry.subject, parent_decision, legacy, delivery_id=notice_id)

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
            record(conn, "report_floor", entry.subject, extra, None, delivery_id=identity)
            subscriptions.notify(conn, identity, entry.subject, extra.seat,
                                 f"Failure report from {entry.author}\nReport {row['report_id']}\n{entry.text}",
                                 kind="thread_delivery", event=(entry.kind, entry.detail))
    return result


def report_for_announcement(conn, row):
    # Nothing was admitted on an old release or before the first switch-on.
    if not conn.execute("SELECT 1 FROM kv WHERE k=?", (tags.PARENT_REPORT_DELIVERY,)).fetchone():
        return None
    return recorded(conn, "parent", ("report", row["from_stream_id"], row["report_id"]))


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
            "admitted": 0, "agree": 0, "different": 0, "approved_additions": 0, "examples": [], "by_kind": {},
        })
        group["admitted"] += 1
        group["by_kind"][kind] = group["by_kind"].get(kind, 0) + 1
        data = json.loads(raw)
        chosen = data["decision"]
        choice = [chosen["seat"], chosen["timing"]] if chosen else None
        if choice == data["legacy"]:
            group["agree"] += 1
        elif surface in {"lane_floor", "report_floor"} and choice and data["legacy"] is None:
            group["approved_additions"] += 1
        else:
            group["different"] += 1
            if len(group["examples"]) < 10:
                group["examples"].append({"subject": [kind, stream, identifier], **data})
    return groups
