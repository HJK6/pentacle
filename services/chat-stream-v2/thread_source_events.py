"""Project accepted report and typed notice sources into the thread ledger."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import re

from store_work_index import effective_membership_ids_conn
from thread_placement import seat_placement, tag_targets, work_placement
import thread_tags as tags

REPORT_TABLE = "v2_reports"
OUTBOX_TABLE = "v2_outbound_notices"
TELL_TABLE = "v2_tell_deliveries"
COMPOSITE_REPORTS = "v2_assistant_composite_terminal_reports"
REPORT_STATUSES = frozenset({"done", "progress", "error", "aborted"})
INLINE_KINDS = {"asset_review", "assistant_restore", "context_advisory", "daemon_restart", "guidelines",
                "role_baseline", "screen_monitor", "wmi_daily_brief"}
INTERNAL_TELL_SOURCES = {
    "daemon:assistant-restore": ("assistant_restore", "assistant-restore-notice:"),
    "daemon:guidelines": ("guidelines", "guidelines:"),
    "daemon:restart-notice": ("daemon_restart", "restart-notice:"),
}

# These producers already encode one explicit occurrence in the dedupe key.
# The overloaded carriers and recipient-dependent keys are decoded separately.
NOTICE_KINDS = frozenset({
    "account_cap_blocker", "account_cap_reminder", "account_control_child",
    "account_control_closed_input", "account_control_exempt", "account_control_input_refused",
    "account_control_limit_reached", "account_control_parent", "account_control_spawn_refused",
    "account_control_summary", "account_pool_cap_warning", "account_pool_meter_problem",
    "account_pool_meter_recovered", "assistant_composite_authority", "assistant_composite_authority_request",
    "assistant_lane_ruling_request", "codex_capacity_exhausted", "dispatch_no_reply", "external_work_due",
    "fd_turn_budget", "gate_queue", "heartbeat_silence", "operator_close_children", "owed_due", "reconciler",
    "screen_lease_contended", "screen_lease_revoked", "send_swept", "spawn_delivery_failed",
    "status_card", "status_card_combined", "tree_idle", "wake", "wake_missed", "watch",
    "work_item_tracking",
})

RULING_PREFIXES = {
    "assistant-lane-ruling-overdue:": "assistant_lane_ruling_overdue",
    "assistant-lane-ruling-withdrawn:": "assistant_lane_ruling_withdrawn",
    "assistant-lane-ruling-unruled:": "assistant_lane_ruling_unruled",
    "assistant-lane-ruling-unproven:": "assistant_lane_ruling_unproven",
    "assistant-authority-lost:": "assistant_authority_lost",
    "authority-restore:authority_restored:": "assistant_authority_restored",
    "advisor-session-failed:": "advisor_session_failed",
    "advisor-answer:": "advisor_answer",
}

# Only source coordinates are exported. Notice bodies remain in their source.
SOURCE_FIELDS = (
    "child_generation", "completion_report_id", "episode", "episode_id", "epic_id",
    "failure_code", "intent_kind", "lane_id", "lane_event_id", "lead_notice_id", "notification_id",
    "occurrence", "owed_id", "question_id", "report_id", "revision", "ruling_request_id", "spec_id",
    "wake_id", "watch_id", "work_item",
)
log = logging.getLogger(__name__)


def object_json(value):
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _list_json(value):
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return []
    return decoded if isinstance(decoded, list) else []


def _identity(value):
    return value if isinstance(value, str) and value else None


def _key(*parts):
    return ":".join(str(part) for part in parts)


def report_entry(row):
    row = dict(row) if row is not None else {}
    status = row.get("status")
    reporter = _identity(row.get("from_stream_id"))
    report_id = _identity(row.get("report_id"))
    if not reporter or not report_id or status not in REPORT_STATUSES:
        return None
    kind, detail = ("report", status) if status in {"done", "progress"} else ("failure", "report")
    return tags.Entry(
        ("report", reporter, report_id), kind, tags.timestamp(datetime.fromtimestamp(row["created_at"], timezone.utc)),
        reporter, row.get("summary") or "",
        {"report_id": report_id, "status": status, "reporter_generation": row.get("session_generation")}, detail,
    )


def _legacy_report_entry(row):
    if row is None:
        return None
    report_id, reporter = row["report_id"], row["actor_stream_id"]
    return tags.Entry(
        ("report", reporter, report_id), "report", row["created_at"], reporter, "",
        {"report_id": report_id, "reporter_generation": row["actor_generation"],
         "dispatch_id": row["dispatch_id"], "legacy_terminal_lane": row["lane_id"]}, "done",
    )


def report_source(conn, identity):
    return conn.execute(f"SELECT * FROM {REPORT_TABLE} WHERE report_id=?", (identity,)).fetchone()


def _report_subject(conn, identity, *, allow_legacy=False):
    if not identity:
        return ()
    row = report_source(conn, identity)
    if row is not None:
        return (("report", row["from_stream_id"], identity),)
    if allow_legacy:
        legacy = conn.execute(f"SELECT actor_stream_id FROM {COMPOSITE_REPORTS} WHERE report_id=?", (identity,)).fetchone()
        if legacy is not None:
            return (("report", legacy[0], identity),)
    return ()


def _with_placement(entry, placement):
    return replace(entry, pointer={**entry.pointer, "placement": placement})


def _write_entry(conn, entry):
    tags.ensure_entry(conn, entry)
    if not tags.live_tags(conn, entry.subject):
        tags.add_tags(conn, entry, tag_targets(entry.pointer["placement"]), origin="default")


def _report_placement(conn, row, snapshot):
    qualified = _list_json(row["provenance_qualified_spec_ids"])
    return seat_placement(conn, row["from_stream_id"], row["session_generation"], snapshot,
                          accepted_spec=_identity(qualified[0]) if len(qualified) == 1 else None)


def _exists(conn, subject):
    return conn.execute(f"SELECT 1 FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject).fetchone() is not None


def file_report(conn, row, snapshot=None):
    entry = report_entry(row)
    if entry is None or _exists(conn, entry.subject):
        return
    if snapshot is None:
        snapshot = effective_membership_ids_conn(conn)
    _write_entry(conn, _with_placement(entry, _report_placement(conn, row, snapshot)))


def report_accepted(conn, row):
    """Inline view of the accepted report. A filing fault leaves the report intact."""
    if tags.setting(conn, tags.FILING) != "on":
        return
    conn.execute("SAVEPOINT thread_report_projection")
    try:
        tags.ensure_filing_started(conn)
        file_report(conn, row)
    except Exception:
        conn.execute("ROLLBACK TO thread_report_projection")
        log.exception("subsystem=thread_filing source=reports action=defer_after_ingest")
    finally:
        conn.execute("RELEASE thread_report_projection")


@dataclass(frozen=True)
class Notice:
    detail: str
    identity: str
    work_item: str | None = None
    goal: str | None = None
    lane: str | None = None
    related_id: str | None = None

    @property
    def subject(self):
        return "notice", "", self.identity


def _fleet_id(conn, identity):
    if not identity.startswith("d2:"):
        return identity
    # The legacy trim retained the original row and a reversible search domain.
    for row in conn.execute(f"SELECT notice_id FROM {OUTBOX_TABLE} WHERE kind='lane_digest' "
                            "AND terminal_reason='tracking_superseded'"):
        if identity == "d2:" + sha256((row[0] + "/lanes").encode()).hexdigest():
            return row[0]
    return identity


def _ruling_notice(identity, kind, meta):
    rid = _identity(meta.get("ruling_request_id"))
    if kind == "assistant_lane_ruling_request":
        rid = rid or _identity(identity.removeprefix("assistant-lane-ruling:").partition(":")[0])
        return kind, _key(kind, rid) if rid else identity, rid
    if kind != "assistant_lane_ruling_result":
        return kind, identity, rid
    for prefix, detail in RULING_PREFIXES.items():
        if identity.startswith(prefix):
            part = identity.removeprefix(prefix)
            if detail in {"assistant_authority_lost", "assistant_authority_restored"}:
                return detail, identity, None
            rid = rid or part.partition(":")[0]
            canonical = prefix + rid if detail in {"advisor_session_failed", "assistant_lane_ruling_overdue"} else identity
            return detail, canonical, rid
    if identity.startswith("assistant-lane-ruling:") and ":overdue:" in identity:
        rid = rid or identity.split(":")[1]
        return "assistant_lane_ruling_overdue", _key("assistant-lane-ruling", rid, "overdue"), rid
    return None, identity, rid


def _notice(conn, row, meta):
    kind = row["kind"]
    identity = row["dedupe_key"] or row["notice_id"]
    spec = _identity(meta.get("spec_id")) or _identity(meta.get("work_item"))
    goal, lane = _identity(meta.get("epic_id")), _identity(meta.get("lane_id"))
    related = None
    if kind == "lane_digest":
        if meta.get("front_desk_digest") or meta.get("member_notice_ids"):
            return None
        kind, identity = "fleet_snapshot", _fleet_id(conn, row["notice_id"])
    elif meta.get("error_alert_v1") and kind in {"error_alert", "front_desk_held"}:
        if meta.get("typed_digest") or not _identity(meta.get("notification_id")) or type(meta.get("revision")) is not int:
            return None
        kind, related = "error_alert", meta["notification_id"]
        identity = _key(kind, related, meta["revision"], int(meta.get("awareness") is True))
        if meta.get("family") == "work_lane.v1" and meta.get("episode_id"):
            episode = conn.execute("SELECT lane_id FROM v2_work_lane_episodes WHERE episode_id=?",
                                   (meta["episode_id"],)).fetchone()
            lane = lane or (episode[0] if episode is not None else None)
    elif kind in {"assistant_lane_ruling_request", "assistant_lane_ruling_result"}:
        kind, identity, related = _ruling_notice(row["notice_id"], kind, meta)
        if not kind:
            return None
        if related:
            ruling = conn.execute(f"SELECT work_item,json_extract(intent_json,'$.lane_id') FROM {tags.RULING_TABLE} "
                                  "WHERE ruling_request_id=?",
                                  (related,)).fetchone()
            if ruling is not None:
                spec, lane = spec or ruling[0], lane or ruling[1]
    elif kind not in NOTICE_KINDS or meta.get("completion_report_id"):
        return None
    elif kind == "work_item_tracking":
        identity = _identity(meta.get("lead_notice_id")) or identity
    elif kind == "owed_due" and (related := _identity(meta.get("owed_id"))):
        owed = conn.execute("SELECT spec_id,lane_id FROM v2_assistant_owed WHERE owed_id=?", (related,)).fetchone()
        if owed is not None:
            spec, lane = spec or owed[0], lane or owed[1]
    elif kind == "gate_queue" and identity.startswith("gate:"):
        related = identity.removeprefix("gate:").rpartition(":")[0]
        gate = conn.execute("SELECT spec FROM gate_requests WHERE id=?", (related,)).fetchone()
        if gate is not None:
            spec = spec or gate[0]
    return Notice(kind, identity, spec, goal, lane, related)


def outbound_subjects(conn, row):
    """Resolve the canonical source; carriers without a source return no triple."""
    meta = object_json(row["metadata"])
    kind = row["kind"]
    if kind == "report":
        return _report_subject(conn, _identity(meta.get("report_id")))
    if kind == "assistant_composite_authority" and (report_id := _identity(meta.get("completion_report_id"))):
        return _report_subject(conn, report_id, allow_legacy=True)
    if kind == "notification_answer":
        identity = _identity(meta.get("question_id"))
        return (("answer", "", identity),) if identity else ()
    if kind in {"front_desk_held", "spec_completion_subscription"}:
        subject = meta.get("thread_subject")
        if (isinstance(subject, list) and len(subject) == 3 and all(isinstance(part, str) for part in subject)
                and subject[0] and subject[2]):
            return (tuple(subject),)
        if identity := _identity(meta.get("lane_event_id")):
            return (("spec_completion", "", identity),)
    if kind == "assistant_lane_ruling_result" and row["notice_id"].startswith("assistant-lane-ruling-result:"):
        identity = row["notice_id"].removeprefix("assistant-lane-ruling-result:").partition(":")[0]
        proved = conn.execute(f"SELECT 1 FROM {tags.RULING_AUDIT_TABLE} "
                              "WHERE ruling_request_id=? AND event='ruling' LIMIT 1", (identity,)).fetchone()
        return (("ruling", "", identity),) if proved else ()
    notice = _notice(conn, row, meta)
    return (notice.subject,) if notice else ()


def _notice_entry(row, meta, notice):
    pointer = {key: meta[key] for key in SOURCE_FIELDS if key in meta}
    pointer.update(notice_id=row["notice_id"], producer_id=notice.identity, outbox_kind=row["kind"])
    if notice.related_id:
        pointer["source_id"] = notice.related_id
    return tags.Entry(notice.subject, "notice", row["created_at"], row["source_stream_id"] or "daemon",
                      "", pointer, notice.detail)


def _notice_placement(conn, notice, row, meta, snapshot):
    if not (notice.work_item or notice.goal or notice.lane):
        stream = row["source_stream_id"]
        generation = meta.get("child_generation")
        if stream and generation:
            source = tags.seat_assignment(conn, stream)
            if source is not None and source["generation"] == generation and source["work_item"]:
                notice = replace(notice, work_item=source["work_item"])
    return work_placement(conn, notice.work_item, snapshot, basis="producer", lane=notice.lane, goal=notice.goal)


def _outbox_projection(conn, row, snapshot):
    meta = object_json(row["metadata"])
    notice = _notice(conn, row, meta)
    if notice is None:
        # A legacy composite terminal report can have a durable source distinct
        # from the modern report RPC. Modern wrappers only carry an existing row.
        if (row["kind"] == "assistant_composite_authority"
                and (report_id := _identity(meta.get("completion_report_id")))
                and report_source(conn, report_id) is None):
            legacy = conn.execute(f"SELECT * FROM {COMPOSITE_REPORTS} WHERE report_id=?", (report_id,)).fetchone()
            if entry := _legacy_report_entry(legacy):
                placement = work_placement(conn, None, snapshot, basis="producer", lane=legacy["lane_id"])
                return _with_placement(entry, placement)
        return None
    if _exists(conn, notice.subject):
        return None
    original = conn.execute(f"SELECT * FROM {OUTBOX_TABLE} WHERE notice_id=?", (notice.identity,)).fetchone()
    if original is not None:
        row, meta = original, object_json(original["metadata"])
    placement = _notice_placement(conn, notice, row, meta, snapshot)
    return _with_placement(_notice_entry(row, meta, notice), placement)


def file_notice(conn, row, snapshot):
    if entry := _outbox_projection(conn, row, snapshot):
        _write_entry(conn, entry)


def _inline_origin(row):
    delivery = object_json(object_json(row["reply"]).get("delivery"))
    origin = object_json(delivery.get("notice_source"))
    tell_id = row["tell_id"]
    if delivery.get("outbound_notice") or delivery.get("sender_kind") in {"peer", "operator"}:
        return None
    if origin.get("detail") in INLINE_KINDS:
        return delivery, origin
    sender = delivery.get("from_stream_id")
    if service := delivery.get("sender_service_id"):
        if service == "codex-reset-monitor":
            return delivery, {"detail": "screen_monitor", "service_actor": service}
        if isinstance(service, str) and service.endswith(":wmi-daily-brief"):
            return delivery, {"detail": "wmi_daily_brief", "service_actor": service}
    if sender in INTERNAL_TELL_SOURCES:
        kind, prefix = INTERNAL_TELL_SOURCES[sender]
        if tell_id.startswith(prefix):
            return delivery, {"detail": kind}
    if not sender and re.fullmatch(r"context-nudge:[0-9a-f]{64}", tell_id):
        return delivery, {"detail": "context_advisory"}
    return None


def inline_entry(row):
    origin = _inline_origin(row)
    if origin is None:
        return None
    delivery, source = origin
    detail = source["detail"]
    tell_id = row["tell_id"]
    return tags.Entry(
        ("notice", "", _key(detail, tell_id)), "notice",
        tags.timestamp(datetime.fromtimestamp(row["created_at"], timezone.utc)),
        source.get("service_actor") or delivery.get("from_stream_id") or "daemon", "",
        {"tell_id": tell_id, "producer_id": tell_id, "source": source}, detail,
    )


def inline_subject(conn, row):
    entry = inline_entry(row)
    return entry.subject if entry is not None else None


def file_inline(conn, row, snapshot):
    entry = inline_entry(row)
    if entry is not None and not _exists(conn, entry.subject):
        _write_entry(conn, _with_placement(entry, _inline_placement(conn, entry, snapshot)))


def _inline_placement(conn, entry, snapshot):
    source = entry.pointer["source"]
    subject = tags.seat_assignment(conn, source["subject_stream"]) if source.get("subject_stream") else None
    spec = None
    if subject is not None and subject["generation"] == source.get("subject_generation"):
        spec = subject["work_item"]
    return work_placement(conn, spec, snapshot, basis="producer")


def _ruling_rows(conn, identity):
    # Only needed when the materialized representative was removed. Ordinary
    # rebuilds use its indexed notice_id. Match identities through _notice.
    raw_kind = ("assistant_lane_ruling_request" if identity.startswith("assistant_lane_ruling_request:")
                else "assistant_lane_ruling_result")
    return conn.execute(f"SELECT * FROM {OUTBOX_TABLE} WHERE kind=? ORDER BY rowid", (raw_kind,))


def _matching_notices(conn, identity, pointer):
    representative = conn.execute(f"SELECT * FROM {OUTBOX_TABLE} WHERE notice_id=? OR dedupe_key=? LIMIT 1",
                                  (pointer.get("notice_id") or identity, identity)).fetchone()
    if representative is not None:
        yield representative
        return
    if identity.startswith("error_alert:"):
        parts = identity.removeprefix("error_alert:").rsplit(":", 2)
        if len(parts) == 3 and parts[1].isdecimal():
            notification, revision, _ = parts
            yield from conn.execute(f"""SELECT * FROM {OUTBOX_TABLE} WHERE kind IN ('error_alert','front_desk_held')
                AND json_extract(metadata,'$.notification_id')=? AND CAST(json_extract(metadata,'$.revision') AS TEXT)=?
                ORDER BY rowid""", (notification, revision))
    elif identity.startswith(("assistant_lane_ruling_request:", "assistant-lane-ruling-overdue:",
                              "assistant-lane-ruling:", "advisor-session-failed:")):
        yield from _ruling_rows(conn, identity)


def _saved_pointer(conn, subject):
    row = conn.execute(f"SELECT pointer_json FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject).fetchone()
    return object_json(row[0]) if row is not None else {}


def resolve(conn, kind, identity, stream):
    if kind == "report":
        row = report_source(conn, identity)
        entry = report_entry(row)
        if entry is None:
            row = conn.execute(f"SELECT * FROM {COMPOSITE_REPORTS} WHERE report_id=?", (identity,)).fetchone()
            entry = _legacy_report_entry(row)
        if entry is None or stream not in (None, entry.subject[1]):
            return None
        place = _saved_pointer(conn, entry.subject).get("placement")
        if place is None:
            snapshot = effective_membership_ids_conn(conn)
            if "legacy_terminal_lane" in entry.pointer:
                place = work_placement(conn, None, snapshot, basis="producer", lane=row["lane_id"])
            else:
                place = _report_placement(conn, row, snapshot)
        return _with_placement(entry, place)
    if stream not in (None, ""):
        return None
    pointer = _saved_pointer(conn, ("notice", "", identity))
    place = pointer.get("placement")
    detail, _, inline_id = identity.partition(":")
    if detail in INLINE_KINDS and inline_id:
        row = conn.execute(f"SELECT * FROM {TELL_TABLE} WHERE tell_id=?", (inline_id,)).fetchone()
        if row is not None and (entry := inline_entry(row)) is not None and entry.subject[2] == identity:
            return _with_placement(entry, place if place is not None else
                                   _inline_placement(conn, entry, effective_membership_ids_conn(conn)))
    for row in _matching_notices(conn, identity, pointer):
        meta = object_json(row["metadata"])
        notice = _notice(conn, row, meta)
        if notice is not None and notice.identity == identity:
            if place is None:
                place = _notice_placement(conn, notice, row, meta, effective_membership_ids_conn(conn))
            return _with_placement(_notice_entry(row, meta, notice), place)
    return None


REBUILD_SOURCES = ("reports", "notices", "inline_notices")


def rebuild_entry(conn, source, row, snapshot):
    if source == "notices":
        return _outbox_projection(conn, row, snapshot)
    if source == "reports":
        if (entry := report_entry(row)) is not None and not _exists(conn, entry.subject):
            return _with_placement(entry, _report_placement(conn, row, snapshot))
    elif (entry := inline_entry(row)) is not None and not _exists(conn, entry.subject):
        return _with_placement(entry, _inline_placement(conn, entry, snapshot))
    return None


def audit_reports(conn, since):
    after = tags.instant(since).timestamp() if since is not None else 0
    rows = conn.execute(f"""SELECT r.status,e.subject_id,e.pointer_json FROM {REPORT_TABLE} r
        LEFT JOIN v2_thread_entries e ON e.subject_kind='report' AND e.subject_stream=r.from_stream_id
        AND e.subject_id=r.report_id AND e.source_missing=0 WHERE r.created_at>=?""", (after,))
    statuses, reasons, bases = Counter(), Counter(), Counter()
    filed = placed = 0
    for status, subject_id, pointer in rows:
        statuses[status] += 1
        if subject_id is None:
            continue
        filed += 1
        placement = object_json(object_json(pointer).get("placement"))
        if any(placement.get(target) for target in ("work_item", "goal", "lane")):
            placed += 1
        if reason := placement.get("unknown"):
            reasons[reason] += 1
        if basis := placement.get("basis"):
            bases[basis] += 1
    return {"ingested": sum(statuses.values()), "filed": filed, "placed": placed,
            "by_status": dict(statuses), "placement_reasons": dict(reasons), "placement_bases": dict(bases)}


def audit_notices(conn, since):
    """Compare retained notice occurrences with their filed source and place."""
    after = tags.timestamp(tags.instant(since)) if since is not None else "1970-01-01T00:00:00Z"
    groups = {}

    def measure(path, recipient, subjects, gap):
        group = groups.setdefault((path, recipient), {
            "path": path, "recipient_stream_id": recipient, "total": 0, "filed": 0, "placed": 0,
            "reasons": Counter(),
        })
        group["total"] += 1
        if not subjects:
            group["reasons"][gap] += 1
            return
        rows = [conn.execute(f"SELECT pointer_json,source_missing FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}",
                             subject).fetchone() for subject in subjects]
        if any(row is None or row["source_missing"] for row in rows):
            group["reasons"]["source_unfiled"] += 1
            return
        group["filed"] += 1
        places = [object_json(object_json(row["pointer_json"]).get("placement")) for row in rows]
        if any(any(place.get(kind) for kind in ("work_item", "goal", "lane")) for place in places):
            group["placed"] += 1
        elif any(kind in {"goal", "lane"} for subject in subjects for kind, _ in tags.live_tags(conn, subject)):
            group["placed"] += 1
        else:
            reason = next((place["unknown"] for place in places if place.get("unknown")), "source_unplaced")
            group["reasons"][reason] += 1

    notices = conn.execute(f"""SELECT * FROM {OUTBOX_TABLE}
        WHERE delivered_at IS NOT NULL AND julianday(delivered_at)>=julianday(?)""", (after,))
    for row in notices:
        meta = object_json(row["metadata"])
        gap = ("delivery_carrier" if meta.get("front_desk_digest") or meta.get("typed_digest")
               or row["kind"] == "front_desk_held" else "notice_source_unclassified")
        measure(row["kind"], row["recipient_stream_id"], outbound_subjects(conn, row), gap)

    tells = conn.execute(f"""SELECT * FROM {TELL_TABLE} WHERE json_valid(reply)
        AND json_extract(reply,'$.delivery.delivery_status')='delivered'
        AND json_extract(reply,'$.delivery.submission_confirmed')=1
        AND json_extract(reply,'$.reply.submission_confirmed')=1
        AND (created_at>=? OR julianday(json_extract(reply,'$.delivery.proof_event_at'))>=julianday(?)
                           OR julianday(json_extract(reply,'$.delivery.delivery_ack_at'))>=julianday(?))""",
                         (tags.instant(after).timestamp(), after, after))
    for row in tells:
        if entry := inline_entry(row):
            delivery = object_json(object_json(row["reply"]).get("delivery"))
            measure(entry.detail, delivery.get("to_stream_id") or "unattributed", (entry.subject,), "notice_source_unclassified")

    native = conn.execute("""SELECT count(*) FROM v2_spawn_outcomes WHERE state='delivered' AND updated_at>=?
        AND json_valid(delivery_receipt) AND json_extract(delivery_receipt,'$.transport') IN ('native_argv','direct','staged')""",
                          (tags.instant(after).timestamp(),)).fetchone()[0]
    beats = conn.execute("""SELECT count(*) FROM v2_heartbeat_runs WHERE outcome IN ('confirmed','uncertain')
        AND happened_at>=?""", (tags.instant(after).timestamp(),)).fetchone()[0]
    return {"groups": list(groups.values()), "native_gaps": {"startup_prompt": native, "heartbeat_paste": beats}}
