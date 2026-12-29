"""Per-item tracking incidents. All transitions share the lane sweep's writer transaction."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
import uuid
import store_call_diag

import thread_delivery_resolver as resolver
import work_expected_waits as expected_waits

from outbound_notices import ensure_notice_marker
from store_lifecycle_authority import configured, front_desk_principal
from store_routing import _insert_outbound_notice_conn
from store_work_index import _SPEC_ID_CHUNK, _observed_record, _state_conn
from work_attendance import WORKING_STATUSES, attendance_desk_conn, attendance_ids, attendance_rows_conn, item_seat
from work_lane_progress import member_status_behind, stale_interval_h
from work_owed import owed_dispositions_conn
from work_unattended import unattended_work_conn

REPEAT_SECONDS = 3600
DESK_COPY_REPEAT = 4
GRACE_SECONDS = 600
GRACE_CONDITIONS = {"unattended", "seats_on_stopped_item"}
ROW_CONDITIONS = {"seats_on_stopped_item", "no_progress", "blocked_idle"}
RETIRED_LANE_CODES = {"lane_stale", "lane_lead_lost"}
KIND = "work_item_tracking"
EXPIRY = "2026-11-23T19:00:00+00:00"


def epoch(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def enabled():
    return os.environ.get("PENTACLE_ITEM_TRACKING_RELEASE", "1") == "1"


def active(conn):
    return enabled() and conn.execute("SELECT 1 FROM v2_item_tracking_activation").fetchone() is not None


def activate(conn, stamp):
    if not enabled():
        return False
    if active(conn):
        return True
    clearance = os.environ.get("PENTACLE_ITEM_TRACKING_CLEARANCE_SHA256", "")
    if re.fullmatch(r"[0-9a-f]{64}", clearance):
        reason = "clearance"
    elif epoch(stamp) >= epoch(EXPIRY):
        reason, clearance = "expiry", None
    else:
        return False
    retire_legacy(conn, stamp)
    conn.execute("INSERT INTO v2_item_tracking_activation VALUES (1,?,?,?)", (stamp, reason, clearance))
    return True


def retire_legacy(conn, stamp):
    """Cancel only pre-input status openings. Release unrelated folded members for normal batching."""
    rows = conn.execute("""SELECT n.* FROM v2_outbound_notices n
        WHERE n.kind IN ('front_desk_held','error_alert','lane_digest')
        AND n.delivered_at IS NULL AND n.terminal_at IS NULL AND (n.lease_until IS NULL OR n.lease_until<=?)
        AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=n.tell_id)""", (epoch(stamp),)).fetchall()
    def behind(metadata):
        return metadata.get("family") == "work_lane.v1" and conn.execute(
            "SELECT 1 FROM v2_work_lane_episodes WHERE kind='status_behind' AND episode_id=?",
            (metadata.get("episode_id"),)).fetchone() is not None
    for row in rows:
        meta = json.loads(row["metadata"])
        if row["kind"] == "lane_digest":
            from message_envelopes import build_message_envelope, match_message_envelope
            data = match_message_envelope(row["body"]) or {}
            if "unattended_work" not in data and "owed_dispositions" not in data:
                continue
            # Preserve the lane inventory in a new immutable notice.
            nid = "d2:" + hashlib.sha256((row["notice_id"] + "/lanes").encode()).hexdigest()
            body = build_message_envelope("lane_digest", notice_id=nid, lanes=data["lanes"],
                                          evaluated_at=data["evaluated_at"])
            _insert_outbound_notice_conn(conn, notice_id=nid, tell_id=nid, kind="lane_digest",
                dedupe_key=nid, recipient_stream_id=row["recipient_stream_id"], body=body, metadata=meta)
        elif meta.get("typed_digest"):
            members = list(conn.execute("""SELECT notice_id,metadata FROM v2_outbound_notices
                WHERE notice_id IN (SELECT value FROM json_each(?)) AND terminal_reason='folded_into_digest'""",
                (json.dumps(meta.get("member_notice_ids", [])),)))
            obsolete = {m[0] for m in members if behind(json.loads(m[1]))}
            if not obsolete:
                continue
            for member_id, _ in members:
                if member_id not in obsolete:
                    conn.execute("""UPDATE v2_outbound_notices SET terminal_at=NULL,terminal_reason=NULL,
                        metadata=json_remove(metadata,'$.folded_into_notice_id') WHERE notice_id=?""", (member_id,))
        elif not behind(meta):
            continue
        conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='tracking_superseded' WHERE notice_id=?",
                     (stamp, row["notice_id"]))


def retire_lane_alerts(conn, stamp):
    """One upgrade transaction for legacy episodes and their pending transport."""
    marker = "work_lane_rule_alerts_retired"
    if not conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES (?,?)", (marker, stamp)).rowcount:
        return
    conn.execute("UPDATE v2_work_lane_episodes SET cleared_at=? WHERE cleared_at IS NULL "
                 "AND kind IN ('stale','lead_lost')", (stamp,))
    retired = {r[0] for r in conn.execute("""
        SELECT notice_id FROM v2_outbound_notices
        WHERE kind IN ('error_alert','front_desk_held') AND delivered_at IS NULL
          AND json_extract(metadata,'$.family')='work_lane.v1'
          AND (json_extract(metadata,'$.code') IN ('lane_stale','lane_lead_lost')
               OR json_extract(metadata,'$.episode_id') IN
                  (SELECT episode_id FROM v2_work_lane_episodes WHERE kind IN ('stale','lead_lost')))
    """)}
    # An attempted digest still owns its tell for evidence-only settlement.
    # Refolding those survivors could deliver them twice.
    for digest in conn.execute("""SELECT n.notice_id,n.metadata FROM v2_outbound_notices n
        WHERE n.kind IN ('error_alert','front_desk_held') AND n.delivered_at IS NULL AND n.terminal_at IS NULL
          AND json_extract(n.metadata,'$.typed_digest')=1
          AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=n.tell_id)""").fetchall():
        members = json.loads(digest["metadata"]).get("member_notice_ids") or []
        if retired.isdisjoint(members):
            continue
        for identity in members:
            if identity not in retired:
                conn.execute("""UPDATE v2_outbound_notices SET terminal_at=NULL,terminal_reason=NULL,
                    metadata=json_remove(metadata,'$.folded_into_notice_id')
                    WHERE notice_id=? AND terminal_reason='folded_into_digest'
                    AND json_extract(metadata,'$.folded_into_notice_id')=?""", (identity, digest["notice_id"]))
        retired.add(digest["notice_id"])
    conn.executemany("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='tracking_superseded' "
                     "WHERE notice_id=? AND (terminal_at IS NULL OR terminal_reason='folded_into_digest')",
                     [(stamp, identity) for identity in retired])


def timing(name, default):
    value = int(os.environ.get(name, default))
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def decode_remaining(conn, state, decoded, episode_phases=None):
    """Add the observations the lane rows did not decode, so ``decoded`` holds every stored item."""
    remaining = [row[0] for row in conn.execute("SELECT spec_id FROM v2_work_item_observations")
                 if row[0] not in decoded]
    for start in range(0, len(remaining), _SPEC_ID_CHUNK):
        chunk = remaining[start:start + _SPEC_ID_CHUNK]
        with store_call_diag.episode_phase(episode_phases if start == 0 else None, "tracking_observation_query"):
            rows = conn.execute("SELECT spec_id,record_json FROM v2_work_item_observations "
                                f"WHERE spec_id IN ({','.join('?' for _ in chunk)})", chunk)
        for row, record in store_call_diag.sampled_observation_rows(rows, episode_phases, "tracking", json.loads):
            decoded[row[0]] = _observed_record(record, state)


def item_seat_conditions(conn, lanes, stamp, causes, uncertain, spec_id, question_specs, episode_phases=None,
                         state=None, decoded=None):
    state = state if state is not None else _state_conn(conn)
    seats = defaultdict(list)
    try:
        desk = attendance_desk_conn(conn)
        for row in attendance_rows_conn(conn):
            if item_seat(row, row["stream_id"], desk):
                for identity in attendance_ids(row):
                    seats[identity].append((row["stream_id"], row["session_generation"]))
        seat_known = True
    except ValueError:
        seats.clear()
        seat_known = False
    packet_items, packet_unknown = set(), set()
    for lane in lanes:
        if lane["work_state"] == "done":
            continue
        members = {m["spec_id"] for m in lane["_members"] if m.get("terminal") not in {"completed", "deprecated"}}
        if lane["_activity_external_known"]:
            packet_items.update(packet["spec_id"] for packet in lane["_external_packets"]["packets"]
                                if packet["spec_id"] in members)
        else:
            packet_unknown.update(members)
    stale_h = stale_interval_h()
    now = epoch(stamp)
    stale_before = now - stale_h * 3600
    select = " WHERE o.spec_id=?" if spec_id else ""
    if decoded is None:
        with store_call_diag.episode_phase(episode_phases, "tracking_observation_query"):
            rows = conn.execute("""SELECT o.spec_id,o.record_json,d.until_at,d.deferred_by,d.reason,d.wait_kind,
                                d.ended_at,d.ended_reason
                                FROM v2_work_item_observations o LEFT JOIN v2_work_item_deferrals d USING (spec_id)""" + select,
                                (spec_id,) if spec_id else ())
        observed = ((row, _observed_record(record, state)) for row, record in
                    store_call_diag.sampled_observation_rows(rows, episode_phases, "tracking", json.loads))
    else:
        deferrals = {row[0]: row for row in conn.execute(
            "SELECT spec_id,NULL,until_at,deferred_by,reason,wait_kind,ended_at,ended_reason FROM v2_work_item_deferrals")}
        observed = ((deferrals.get(identity, (identity, *(None,) * 7)), record) for identity, record in decoded.items())
    for row, record in observed:
        identity, _, until_at, deferred_by, reason, wait_kind, ended_at, ended_reason = row
        member = record["member"]
        conditions = uncertain[identity]
        deferral = dict(until_at=until_at, deferred_by=deferred_by, reason=reason, wait_kind=wait_kind,
                        ended_at=ended_at, ended_reason=ended_reason) if until_at else None
        deferred = expected_waits.deferring(deferral, member, now, available=bool(state["available"]))
        if not state["available"] or member.get("observation", {}).get("quality") != "fresh":
            conditions.update(ROW_CONDITIONS - {"blocked_idle"} if deferred else ROW_CONDITIONS)
            continue
        clock = record.get("progress_at") or member.get("checkpoint_first_observed_at")
        if member.get("status") == "blocked" and not deferred:
            if question_specs is None or not (until_at or clock):
                conditions.add("blocked_idle")
            elif identity not in question_specs and (until_at or epoch(clock) < stale_before):
                context = (expected_waits.due_context(deferral) if until_at else
                           f"Blocked with no update for over {str(stale_h).removesuffix('.0')} hours.")
                action = (f"{context} Do one: clear the blocker and move the item to its real status; "
                          "if it needs the operator, have the front desk ask him with a card for this item; "
                          + (expected_waits.renew_action(identity) + "; "
                             if wait_kind == expected_waits.WAIT_KIND else
                             f"for an outside wait, run agent-orch work defer {identity} --until <time> "
                             "--reason <text> and name the party; ")
                          + "or, if the operator has set it aside, move it to backlog with the reason.")
                causes[identity]["blocked_idle"] = cause(
                    "blocked_idle", "progress_checkpoint", identity, at=until_at or clock, action=action)
                if until_at:
                    causes[identity]["blocked_idle"]["deferral"] = [until_at, deferred_by, reason]
        working = member.get("status") in WORKING_STATUSES
        attending = sorted(seats.get(identity, ()))
        if not working and not seat_known:
            conditions.add("seats_on_stopped_item")
        if not working and attending:
            stopped = cause(
                "seats_on_stopped_item", "stopped_item", identity,
                action=("Close or detach these seats from the item, or move the item to a working status: "
                        + ", ".join(stream for stream, _ in attending) + "."))
            stopped["seat_generations"] = [list(seat) for seat in attending]
            causes[identity]["seats_on_stopped_item"] = stopped
        # Either arm can prove no progress independently of the other.
        if (working and attending) or identity in packet_items:
            if not clock:
                conditions.add("no_progress")
            elif epoch(clock) < stale_before:
                causes[identity]["no_progress"] = cause(
                    "no_progress", "progress_checkpoint", identity, at=clock,
                    action="Record progress in the item's Status line or move the item to its real status.")
        elif (working and not seat_known) or identity in packet_unknown:
            conditions.add("no_progress")


def apply_grace(conn, observed, uncertain, available, stamp, *, spec_id=None, persist=False):
    select = " WHERE spec_id=?" if spec_id else ""
    first = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT spec_id,condition,first_seen_at FROM v2_item_tracking_grace" + select,
        (spec_id,) if spec_id else ())}
    overdue = {(spec, condition) for spec, causes in observed.items()
               for condition in GRACE_CONDITIONS & causes.keys()}
    if persist:
        conn.executemany("""DELETE FROM v2_item_tracking_grace WHERE spec_id=? AND condition=?
            AND EXISTS (SELECT 1 FROM v2_work_item_observations WHERE spec_id=v2_item_tracking_grace.spec_id
            AND json_extract(record_json,'$.member.observation.quality')='fresh')""", [
            (spec, condition) for spec, condition in first.keys() - overdue
            if available and condition not in uncertain.get(spec, ())])
        conn.executemany("INSERT INTO v2_item_tracking_grace VALUES (?,?,?)", [
            (spec, condition, stamp) for spec, condition in overdue - first.keys()])
    grace = timing("WORK_ALERT_GRACE_S", GRACE_SECONDS)
    for spec, condition in overdue:
        started = first.get((spec, condition), stamp)
        if epoch(stamp) - epoch(started) < grace:
            del observed[spec][condition]
        else:
            observed[spec][condition]["grace_first_seen_at"] = started


def cause(condition, kind, ident, *, at=None, actor=None, generation=None, role=None, gate=None, outcome=None, reason=None, action):
    return dict(condition=condition, event_kind=kind, event_id=ident, event_at=at, actor=actor or "unknown", actor_generation=generation,
                seat_role=role or "unknown", gate=gate or "legacy/unknown",
                gate_outcome=outcome or "legacy/unknown", gate_reason=reason, action=action)


def collect(conn, lanes, stamp, *, spec_id=None, question_specs=None, episode_phases=None,
            snapshot=None, decoded=None):
    """``snapshot`` and ``decoded`` come from the lane rows of the same transaction (the full pass only)."""
    state = snapshot["state"] if snapshot is not None else None
    if decoded is not None:
        decode_remaining(conn, state, decoded, episode_phases)
    causes = defaultdict(dict)
    uncertain = defaultdict(set)
    for lane in sorted(lanes, key=lambda lane: lane["lane_id"]):
        if lane["work_state"] == "done" or (lane["work_state"] == "paused" and lane.get("parked_at")):
            continue
        for member in lane["_members"]:
            spec = member["spec_id"]
            if spec_id is not None and spec != spec_id:
                continue
            if member.get("observation", {}).get("quality") != "fresh":
                uncertain[spec].add("status_behind")
            if not member_status_behind(member, stamp, lane["_work_index_available"]) or "status_behind" in causes.get(spec, {}):
                continue
            event = member["_latest_event"]
            rid = member["_latest_report_id"]
            report = conn.execute("SELECT from_stream_id,status_freshness FROM v2_reports WHERE report_id=?", (rid,)).fetchone()
            proof = json.loads(report[1] or "{}") if report else {}
            if not isinstance(proof, dict) or (proof.get("report_id"), proof.get("spec_id")) != (rid, spec):
                proof = {}
            causes[spec]["status_behind"] = cause("status_behind", event["kind"], rid,
                at=event["at"], actor=report[0] if report else None, generation=proof.get("generation"),
                role=proof.get("seat_role"), reason=proof.get("cause"),
                gate="report_status_freshness" if proof else None, outcome=proof.get("outcome"),
                action=f"Read agent-orch work-lane show {lane['lane_id']} --members and update this item's Status.")
    unattended = unattended_work_conn(conn, spec_id=spec_id, snapshot=snapshot, decoded=decoded)
    for item in unattended["omitted"]:
        uncertain[item["spec_id"]].add("unattended")
    for item in unattended["items"]:
        spec = item["spec_id"]
        row = conn.execute("SELECT * FROM v2_work_attendance_causes WHERE spec_id=? "
                           "ORDER BY observed_at DESC,gate LIMIT 1", (spec,)).fetchone()
        evidence = dict(row) if row else {}
        # A cleared occurrence cannot lend its gate outcome to a later loss.
        old = conn.execute("SELECT cleared_at,prior_clear FROM v2_item_tracking WHERE spec_id=?", (spec,)).fetchone()
        boundary = (old["cleared_at"] or old["prior_clear"]) if old else None
        if evidence and boundary and epoch(evidence["observed_at"]) <= epoch(boundary):
            evidence = {}
        causes[spec]["unattended"] = cause("unattended", evidence.get("gate") or "owner_missing",
            evidence.get("observed_at") or spec, at=evidence.get("observed_at"), actor=evidence.get("stream_id"),
            role=evidence.get("seat_role"), generation=evidence.get("generation"),
            gate=evidence.get("gate"), outcome=evidence.get("cause"),
            action="Put a lead on the item or move it out of in progress.")
    item_seat_conditions(conn, lanes, stamp, causes, uncertain, spec_id, question_specs, episode_phases,
                         state, decoded)
    debts = defaultdict(list)
    owed = owed_dispositions_conn(conn, now=epoch(stamp), spec_id=spec_id)
    for debt in owed["items"]:
        debts[debt["spec_id"]].append(debt)
    for item in owed.get("shipped_pending_closure", ()):
        if item.get("closure_held"):
            # A valid expected wait, or its undelivered due review, goes first; work owed shows why.
            continue
        # One occurrence per shipment; reassignment changes only who is named.
        causes[item["spec_id"]]["shipped_pending_closure"] = cause(
            "shipped_pending_closure", "release_report", item["report_id"],
            actor=item["recipient_stream_id"], action="The accountable lead closes it with agent-orch work certify "
            "and the publisher move, or withdraws the release.")
    for spec, items in debts.items():
        debt = items[-1]
        identity = hashlib.sha256(json.dumps([(i["closing_stream_id"], i["session_generation"], i["closed_at"])
                                              for i in items]).encode()).hexdigest()
        text = "Read agent-orch work owed --json and record the ended assignment’s disposition."
        text += " If work continues, run agent-orch work resolve-owed <owed_id> --under <stream_id>."
        if any(i["quality"] == "unknown" for i in items):
            text += " Verify the source status and the assignment baseline first."
        causes[spec]["owed"] = cause("owed", "assignment_ended", identity, actor=debt["closing_stream_id"],
                                     at=debt["closed_at"], generation=debt["session_generation"], role=debt.get("seat_role"), action=text)
        causes[spec]["owed"].update(assignment_started_at=debt["started_at"], debt_count=len(items),
                                     source_quality="unknown" if any(i["quality"] == "unknown" for i in items) else "fresh")
    return causes, uncertain, unattended["available"]


def revision(value):
    return (value["condition"], value["event_id"], value["gate"], value["gate_outcome"],
            value.get("grace_first_seen_at"), tuple(tuple(seat) for seat in value.get("seat_generations", ())),
            value.get("deferral"))


def delivery_changed(cause, prior):
    previous = prior.get(cause["condition"])
    if previous is None or revision(cause) != revision(previous):
        return True
    # A continuous legacy row may have been rewritten without the occurrence field.
    occurrence = cause.get("cause_occurrence")
    return occurrence is not None and occurrence != previous.get("cause_occurrence")


def _open_lane(lane):
    return lane["work_state"] not in {None, "done"} and not (
        lane["work_state"] == "paused" and lane.get("parked_at"))


def _item_lane(conn, spec, snapshot):
    from store_work_index import effective_membership_ids_conn

    if snapshot is None:
        snapshot = effective_membership_ids_conn(conn)
    matching = [dict(row) for row in conn.execute(
        "SELECT lane_id,stream_id,work_state,parked_at,bound_stream_id,bound_generation,bound_backend_kind,"
        "accountable_thread_id FROM v2_assistant_composite_lanes")
        if spec in snapshot["membership"].get(row["lane_id"], ())]
    matching = [lane for lane in matching if _open_lane(lane)]
    return matching[0] if len(matching) == 1 else None


def item_lead_conn(conn, spec, snapshot=None):
    from store_work_lanes import lane_executor_conn

    lane = _item_lane(conn, spec, snapshot)
    if lane and (lead := lane_executor_conn(conn, lane)):
        return lead["stream_id"], lead["generation"]
    return None


def resolved_notice(row, metadata):
    notice_id = row.get("notice_id") if isinstance(row, dict) else row["notice_id"]
    return (row["kind"] == "thread_delivery" and metadata.get("tracking_resolved") is True
            and metadata.get("thread_subject") == ["notice", "", notice_id]
            and isinstance(metadata.get("occurrence"), int)
            and isinstance(metadata.get("spec_id"), str))


def _record_admission(conn, subject, decision):
    from thread_delivery_cutover import RETIRED, has_table, record

    # Absent ledger tables skip only the saved admission; any write error still rolls the pass back.
    if has_table(conn, "v2_thread_filing_state"):
        record(conn, "tracking", subject, decision, None, comparison=RETIRED)


def _tracking_decision(conn, notice_id, spec, lane, desk, owner, led, *, escalation=False):
    detail = "work_item_tracking_desk" if escalation else KIND
    event = resolver.Event(("notice", "", notice_id), "notice", detail,
                           {"lane": lane, "work_item": spec}, "daemon", 0)
    from thread_delivery_cutover import default_rows

    return next(iter(resolver.resolve(event, default_rows(conn),
                                      desk=desk, owner=owner, led=led, parent=None)), None)


def mutate_deferral_conn(conn, msg, auth, stamp):
    from _shared.specs_parser import WORK_SPEC_ID_RE
    from sessions import VerbError
    from store_lifecycle_authority import _actor
    from store_work_index import effective_membership_conn
    from store_work_lanes import UPDATE_TEXT_MAX

    spec = msg.get("spec_id")
    if not isinstance(spec, str) or not WORK_SPEC_ID_RE.fullmatch(spec):
        raise VerbError("work_deferral_invalid", "a canonical spec id is required")
    kind, actor, generation = _actor(auth)
    if kind == "unauthenticated" or auth.get("scoped_principal") or auth.get("dot_principal"):
        raise VerbError("work_deferral_unauthorized", "requires the operator, front desk or bound lane lead")
    snapshot = effective_membership_conn(conn, spec_ids=[spec])
    if kind == "seat":
        try:
            desk = front_desk_principal(conn, configured(conn))
        except ValueError:
            desk = None
        desk_pair = (desk["stream_id"], desk["session_generation"]) if desk else None
        if (actor, generation) != desk_pair and (actor, generation) != item_lead_conn(conn, spec, snapshot):
            raise VerbError("work_deferral_unauthorized", "requires the operator, front desk or bound lane lead")
    expected, renew = msg.get("expected_wait", False), msg.get("renew", False)
    if expected not in (True, False) or renew not in (True, False) or (renew and not expected):
        raise VerbError("work_deferral_invalid", "--renew applies only to --expected-wait")
    if "clear" in msg:
        if msg["clear"] is not True or "until" in msg or "reason" in msg or expected:
            raise VerbError("work_deferral_invalid", "--clear cannot be combined with a deadline, reason or wait")
        removed = conn.execute("DELETE FROM v2_work_item_deferrals WHERE spec_id=?", (spec,)).rowcount
        return {"spec_id": spec, "cleared": bool(removed)}
    reason = msg.get("reason")
    if not isinstance(reason, str) or not (0 < len(reason.strip()) <= UPDATE_TEXT_MAX):
        raise VerbError("work_deferral_invalid", f"a reason of 1 to {UPDATE_TEXT_MAX} characters is required")
    days = expected_waits.MAX_DAYS if expected else 14
    try:
        until = datetime.fromisoformat(msg["until"])
        now = datetime.fromisoformat(stamp)
        valid = until.utcoffset() is not None and now < until <= now + timedelta(days=days)
    except (KeyError, TypeError, ValueError, OverflowError):
        valid = False
    if not valid:
        raise VerbError("work_deferral_invalid", f"use a timezone-qualified deadline within the next {days} days")
    member = snapshot["members"].get(spec) or {}
    if (not snapshot["state"]["available"] or member.get("status") != "blocked"
            or member.get("observation", {}).get("quality") != "fresh"):
        raise VerbError("work_deferral_not_blocked", "a current blocked item is required")
    existing = expected_waits.row_conn(conn, spec)
    current = existing if existing and existing["wait_kind"] == expected_waits.WAIT_KIND else None
    if current and not renew:
        raise VerbError("work_deferral_expected_wait",
                        "this item has an expected wait; " + expected_waits.renew_action(spec) + ", or clear it")
    if renew and not current:
        raise VerbError("work_deferral_invalid", "there is no expected wait to renew")
    until_at = until.astimezone(timezone.utc).isoformat()
    deferred_by = "the operator" if kind == "operator" else actor
    reason = " ".join(reason.split())
    if not expected:
        conn.execute("""INSERT INTO v2_work_item_deferrals (spec_id,until_at,deferred_by,reason) VALUES (?,?,?,?)
            ON CONFLICT(spec_id) DO UPDATE SET until_at=excluded.until_at,deferred_by=excluded.deferred_by,
            reason=excluded.reason""", (spec, until_at, deferred_by, reason))
        return {"spec_id": spec, "until": until_at, "deferred_by": deferred_by, "reason": reason}
    if not expected_waits.has_next_action(member):
        raise VerbError("work_deferral_next_action_missing",
                        "write the next check in the item's Next action, then retry this command")
    try:
        desk = front_desk_principal(conn, configured(conn))
    except ValueError:
        desk = None
    lane = _item_lane(conn, spec, snapshot)
    owner, _ = resolver.lane_owner(conn, lane["lane_id"] if lane else None,
                                   (desk["stream_id"], desk["session_generation"]) if desk else None)
    if not owner:
        raise VerbError("work_deferral_no_recipient", "the item needs a lane lead or a bound front desk to return to")
    if current and epoch(stamp) >= epoch(current["until_at"]) and not expected_waits.due_review_delivered_conn(conn, spec, current):
        raise VerbError("work_deferral_review_pending",
                        "the due review for this wait has not been delivered yet; the wait is unchanged. "
                        "Retry the renewal after the review reaches its recipient.")
    blocked_by = expected_waits.open_dependencies_conn(conn, snapshot["records"].get(spec) or {}, snapshot["state"])
    conn.execute("""INSERT OR REPLACE INTO v2_work_item_deferrals
        (spec_id,until_at,deferred_by,reason,wait_kind,registered_at,blocked_by_open,ended_at,ended_reason)
        VALUES (?,?,?,?,?,?,?,NULL,NULL)""",
        (spec, until_at, deferred_by, reason, expected_waits.WAIT_KIND, stamp, json.dumps(blocked_by)))
    from work_lane_updates import wait_change
    wait_change(conn, spec, member, snapshot["assigned"].get(spec), reason, until_at, stamp, bool(current))
    return {"spec_id": spec, "until": until_at, "deferred_by": deferred_by, "reason": reason,
            "expected_wait": True, "renewed": bool(current), "recipient": list(owner)}


def deferral_handlers(store, *, inventory=None):
    async def defer(msg):
        from store_work_lanes import _now

        def mutate(conn):
            return mutate_deferral_conn(conn, msg, msg.get("_auth_context") or {}, _now())

        result = await store._external_work_txn(mutate)
        if result.get("expected_wait") and inventory is not None:
            lanes = inventory()
            if lanes is not None:
                lanes.request_updates()
        return {"type": "work.defer.ok", **result}

    return {"work.defer": defer}


def notice_recipient_conn(conn, notice_id, meta, desk, snapshot=None):
    primary_id = meta.get("lead_notice_id", notice_id)
    item = conn.execute("SELECT 1 FROM v2_item_tracking WHERE spec_id=? AND notice_id=? "
                        "AND verified=1 AND cleared_at IS NULL", (meta["spec_id"], primary_id)).fetchone()
    if not item:
        return None
    desk_pair = (desk["stream_id"], desk["session_generation"]) if desk else None
    if meta.get("tracking_resolved") is True:
        lane = _item_lane(conn, meta["spec_id"], snapshot)
        lane_id = lane["lane_id"] if lane else None
        escalation = "lead_notice_id" in meta
        owner, led = resolver.lane_owner(conn, lane_id, desk_pair)
        if escalation and (not led or owner != tuple(meta["lane_lead"])):
            return None
        decision = _tracking_decision(conn, notice_id, meta["spec_id"], lane_id, desk_pair,
                                      owner, led, escalation=escalation)
        return decision.seat if decision else None
    lead = item_lead_conn(conn, meta["spec_id"], snapshot)
    if "lead_notice_id" in meta:
        return desk_pair if lead == tuple(meta["lane_lead"]) else None
    return lead or desk_pair


def _prior_repeats(conn, last, metadata):
    if "repeat_number" in metadata:
        return metadata["repeat_number"], metadata["first_sent_at"] or last["delivered_at"]
    # Recover already delivered occurrences written before repeat context existed.
    first, repeats = conn.execute("""SELECT MIN(delivered_at),
        COUNT(CASE WHEN json_extract(metadata,'$.delivery_type')='repeat' THEN 1 END)
        FROM v2_outbound_notices
        WHERE (kind=? OR (kind='thread_delivery' AND json_extract(metadata,'$.tracking_resolved')=1))
        AND episode_id=? AND delivered_at IS NOT NULL""", (KIND, last["episode_id"])).fetchone()
    return repeats, first


def _retire_desk_copy(conn, primary_id, stamp):
    if primary_id is not None:
        conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='tracking_superseded'
            WHERE notice_id=? AND delivered_at IS NULL AND terminal_at IS NULL
            AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries WHERE tell_id=v2_outbound_notices.tell_id)""",
            (stamp, primary_id + ":desk"))


def _copy_to_desk(conn, last, meta, lead, desk, stamp, *, lane):
    notice_id = last["notice_id"] + ":desk"
    if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (notice_id,)).fetchone():
        return False
    text = f"Lane lead {lead[0]} received this reminder. The incident is still open.\n" + "\n".join(
        last["body"].splitlines()[1:])
    desk_pair = (desk["stream_id"], desk["session_generation"])
    decision = _tracking_decision(conn, notice_id, meta["spec_id"], lane, desk_pair, lead, True, escalation=True)
    if decision is None:
        return False
    recipient = decision.seat
    subject = ("notice", "", notice_id)
    details = dict(meta, lead_notice_id=last["notice_id"], lane_lead=list(lead), root_generation=recipient[1],
                   tracking_resolved=True, thread_subject=list(subject))
    _record_admission(conn, subject, decision)
    _insert_outbound_notice_conn(conn, notice_id=notice_id, tell_id=notice_id,
        kind="thread_delivery",
        dedupe_key=notice_id, recipient_stream_id=recipient[0], episode_id=last["episode_id"],
        body=ensure_notice_marker(notice_id, text), created_at=stamp, metadata=details)
    return True


def reconcile(conn, lanes, stamp, repeat_seconds=None, *, question_specs=None, episode_phases=None,
              snapshot=None, decoded=None):
    expected_waits.end_invalid_conn(conn, stamp, question_specs)
    observed, uncertain, available = collect(conn, lanes, stamp, question_specs=question_specs,
                                             episode_phases=episode_phases, snapshot=snapshot, decoded=decoded)
    apply_grace(conn, observed, uncertain, available, stamp, persist=True)
    if repeat_seconds is None:
        repeat_seconds = timing("WORK_ALERT_REPEAT_S", REPEAT_SECONDS)
    opened = {r["spec_id"]: r for r in conn.execute("SELECT * FROM v2_item_tracking WHERE cleared_at IS NULL")}
    try:
        desk = front_desk_principal(conn, configured(conn))
    except ValueError:
        desk = None
    item_lanes = defaultdict(list)
    for lane in lanes:
        if _open_lane(lane):
            for member in lane["_members"]:
                item_lanes[member["spec_id"]].append(lane["lane_id"])
    desk_pair = (desk["stream_id"], desk["session_generation"]) if desk else None
    from work_attendance import assigned_owners_conn
    owners = assigned_owners_conn(conn) if observed else {}
    for spec in sorted(opened.keys() | observed.keys()):
        state = opened.get(spec)
        candidates = item_lanes.get(spec, ())
        lane_id = candidates[0] if len(candidates) == 1 else None
        lane_owner, led = resolver.lane_owner(conn, lane_id, desk_pair)
        lead = lane_owner if led and lane_owner != desk_pair else None
        recipient = lane_owner
        fresh = observed.get(spec, {})
        previous = json.loads(state["causes"]) if state else {}
        if any(key in previous and key not in fresh for key in
               ROW_CONDITIONS | {"unattended"}) and not conn.execute(
                "SELECT 1 FROM v2_work_item_observations WHERE spec_id=? "
                "AND json_extract(record_json,'$.member.observation.quality')='fresh'", (spec,)).fetchone():
            uncertain[spec].update(ROW_CONDITIONS | {"unattended"})
        current = {key: value for key, value in previous.items()
                   if not available or key in uncertain.get(spec, ())}
        for key, value in fresh.items():
            # Keep old active causes compatible with notices written before occurrence IDs.
            if key not in previous:
                value = dict(value, cause_occurrence=uuid.uuid4().hex)
            elif "cause_occurrence" in previous[key]:
                value = dict(value, cause_occurrence=previous[key]["cause_occurrence"])
            current[key] = value
        notice = (conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (state["notice_id"],)).fetchone()
                  if state and state["notice_id"] else None)
        verified = bool(fresh)
        changed_after_input = False
        if notice and not notice["delivered_at"] and not notice["terminal_at"]:
            sent = {c["condition"]: c for c in json.loads(notice["metadata"])["tracking_causes"]}
            attempted = conn.execute("SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (notice["tell_id"],)).fetchone()
            if attempted:
                # This row has its own evidence-only recovery. A newly verified
                # cause may need a new message while the old proof is pending.
                changed_after_input = any(delivery_changed(current[key], sent) for key in fresh)
                if current and not changed_after_input:
                    # Evidence-only recovery keeps its notice, while fresh cause clears still commit.
                    if current != previous or bool(state["verified"]) != verified:
                        conn.execute("UPDATE v2_item_tracking SET causes=?,verified=? WHERE spec_id=?",
                                     (json.dumps(current, sort_keys=True), verified, spec))
                    continue
            elif current == previous and ("blocked_idle" in sent) == ("blocked_idle" in fresh):
                if bool(state["verified"]) != verified:
                    conn.execute("UPDATE v2_item_tracking SET verified=? WHERE spec_id=?", (verified, spec))
                continue
            else:
                conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='tracking_superseded' WHERE notice_id=?",
                             (stamp, notice["notice_id"]))
        if not current:
            if state:
                _retire_desk_copy(conn, state["notice_id"], stamp)
            conn.execute("UPDATE v2_item_tracking SET cleared_at=?,verified=0 WHERE spec_id=?", (stamp, spec))
            continue
        if not state:
            conn.execute("""INSERT INTO v2_item_tracking(spec_id,occurrence,opened_at) VALUES (?,1,?)
                          ON CONFLICT(spec_id) DO UPDATE SET occurrence=occurrence+1,opened_at=excluded.opened_at,
                          prior_clear=cleared_at,cleared_at=NULL,notice_id=NULL,last_success=NULL,sequence=0""", (spec, stamp))
            state = conn.execute("SELECT * FROM v2_item_tracking WHERE spec_id=?", (spec,)).fetchone()
        last = notice if notice and notice["delivered_at"] else None
        if not last and state["last_success"]:
            last = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (state["last_success"],)).fetchone()
        conn.execute("UPDATE v2_item_tracking SET causes=?,verified=?,last_success=? WHERE spec_id=?",
                     (json.dumps(current, sort_keys=True), verified, last["notice_id"] if last else None, spec))
        if not verified or not recipient:
            continue
        delivery = "changed" if changed_after_input else "initial"
        first_sent = None
        repeats = 0
        last_meta = json.loads(last["metadata"]) if last else {}
        if last and not changed_after_input:
            prior = {c["condition"]: c for c in last_meta["tracking_causes"]}
            if any(delivery_changed(current[key], prior) for key in fresh):
                delivery = "changed"
            else:
                same_lead = lead and lead == (last["recipient_stream_id"], last_meta["root_generation"])
                if (last["notice_id"] == state["notice_id"] and desk and same_lead
                        and last_meta["delivery_type"] == "repeat"
                        and last_meta.get("repeat_number", 0) >= DESK_COPY_REPEAT
                        and _copy_to_desk(conn, last, last_meta, lead, desk, stamp, lane=lane_id)):
                    continue
                if not same_lead:
                    _retire_desk_copy(conn, state["notice_id"], stamp)
                if epoch(stamp) - epoch(last["delivered_at"]) < repeat_seconds:
                    continue
                delivery = "repeat"
        if last:
            repeats, first_sent = _prior_repeats(conn, last, last_meta)
        if delivery == "repeat":
            repeats += 1
        seq = state["sequence"] + 1
        occurrence = state["occurrence"]
        nid = "tracking:" + hashlib.sha256(json.dumps([spec, occurrence, seq]).encode()).hexdigest()
        # Keep the uncertain cause in the occurrence, but do not send it with a verified cause.
        events = [current[k] for k in sorted(current) if k != "blocked_idle" or k in fresh]
        responsible = owners.get(spec) or [c["actor"] for c in events if c["condition"] in {"owed","unattended","shipped_pending_closure"}
                                           and c["actor"] != "unknown" and c["gate"] != "commission"]
        owner = ", ".join(dict.fromkeys(responsible[:3])) if responsible else "unknown; verify the assignment"
        lines = [f"{e['condition']} ({e['event_kind']}, {e['event_id']} at {e['event_at'] or 'unknown time'}, actor {e['actor']}, {e['gate_outcome']}). {e['action']}"
                 for e in events]
        label = f"repeat {repeats}, first sent {first_sent}" if delivery == "repeat" else delivery
        body = ensure_notice_marker(nid, f"Work tracking {label} for {spec} (owner or last known owner: {owner})\n" + "\n".join(lines))
        _retire_desk_copy(conn, state["notice_id"], stamp)
        decision = _tracking_decision(conn, nid, spec, lane_id, desk_pair, lane_owner, led)
        if decision is None:
            continue
        recipient = decision.seat
        _record_admission(conn, ("notice", "", nid), decision)
        details = dict(spec_id=spec, occurrence=occurrence, delivery_type=delivery, owner=owner,
                       root_generation=recipient[1], tracking_causes=events,
                       repeat_number=repeats, first_sent_at=first_sent,
                       tracking_resolved=True, thread_subject=["notice", "", nid])
        _insert_outbound_notice_conn(conn, notice_id=nid, tell_id=nid,
            kind="thread_delivery", dedupe_key=nid,
            recipient_stream_id=recipient[0], episode_id=f"{spec}/{occurrence}", body=body,
            created_at=stamp, metadata=details)
        conn.execute("UPDATE v2_item_tracking SET sequence=?,notice_id=? WHERE spec_id=?", (seq, nid, spec))


def check_input(conn, notice_id, target, generation, external_config=None, *, question_specs=None, goal_questions=None):
    """Fence the first possible paste against the current source and bound generation."""
    from store_work_index import effective_membership_conn
    from store_work_lanes import _activity_packets_conn, enrich_latest_reports_conn, _now
    from sessions import VerbError
    row = conn.execute("""SELECT metadata,tell_id,notice_id,kind FROM v2_outbound_notices
        WHERE notice_id=? AND terminal_at IS NULL AND delivered_at IS NULL""", (notice_id,)).fetchone()
    if not active(conn) or not row:
        raise VerbError("tracking_changed", "tracking incident changed")
    meta = json.loads(row["metadata"])
    if row["kind"] != KIND and not resolved_notice(row, meta):
        raise VerbError("tracking_changed", "tracking incident changed")
    if conn.execute("SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (row["tell_id"],)).fetchone():
        raise VerbError("tracking_input_owned", "reconcile the existing input receipt")
    try:
        desk = front_desk_principal(conn, configured(conn))
    except ValueError:
        desk = None
    import work_goal_tracking
    if meta.get(work_goal_tracking.NOTICE_KEY):
        if not desk or (target, generation) != (desk["stream_id"], desk["session_generation"]):
            raise VerbError("tracking_changed", "current front desk changed")
        work_goal_tracking.check_input(conn, notice_id, meta, goal_questions)
        return
    item = conn.execute("SELECT causes FROM v2_item_tracking WHERE notice_id=? AND cleared_at IS NULL",
                        (meta.get("lead_notice_id", notice_id),)).fetchone()
    if not item:
        raise VerbError("tracking_changed", "tracking incident changed")
    spec = meta["spec_id"]
    expected = {c["condition"]: c for c in meta["tracking_causes"]}
    if "blocked_idle" in expected and (question_specs is None or spec in question_specs):
        raise VerbError("tracking_changed", "await a current blocked-item question observation")
    snapshot = effective_membership_conn(conn, spec_ids=[spec])
    if (target, generation) != notice_recipient_conn(conn, notice_id, meta, desk, snapshot):
        raise VerbError("tracking_changed", "current reminder recipient changed")
    member = snapshot["members"].get(spec)
    lanes = []
    if member:
        external, external_known = _activity_packets_conn(conn, external_config)
        enrich_latest_reports_conn(conn, [member])
        for lane in conn.execute("SELECT lane_id,work_state,parked_at FROM v2_assistant_composite_lanes"):
            if spec in snapshot["membership"].get(lane["lane_id"], ()):
                lanes.append(dict(lane, _members=[member], _work_index_available=snapshot["state"]["available"],
                                  _external_packets=external, _activity_external_known=external_known))
    stamp = _now()
    causes, unknown, available = collect(conn, lanes, stamp, spec_id=spec, question_specs=question_specs)
    apply_grace(conn, causes, unknown, available, stamp, spec_id=spec)
    fresh = causes.get(spec, {})
    current = json.loads(item["causes"])
    # A mixed notice cannot carry a blocked cause that this check cannot verify.
    if ("blocked_idle" in expected and "blocked_idle" not in fresh
            or not fresh or any(k not in expected or revision(c) != revision(expected[k]) for k, c in fresh.items())
            or any(k not in current or delivery_changed(current[k], expected)
                   or (k not in fresh and available and k not in unknown.get(spec, ())) for k in expected)):
        raise VerbError("tracking_changed", "await a current tracking observation")
