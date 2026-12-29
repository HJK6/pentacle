"""Generation-bound implementation attendance on the daemon's existing writer."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import NamedTuple
import json
import time

from store_specs import EXPLICIT_GRANTS, effective_assignment, normalize_spec_binding_provenance, normalize_spec_ids
from store_watch_wake import _session
from store_work_index import _state_conn
from work_owed import _observation, disposition_commands



class Attendance(NamedTuple):
    owners: dict[str, list[str]]
    uncertain: dict[str, list[str]]
    successors: list[str]
    desk: str


LEAD_ROLES = {"lead", "nexus"}
WORKING_STATUSES = {"analysis", "in_progress"}


def attendance_ids(row):
    """The effective assignment and explicit grants, including on legacy rows."""
    assigned = effective_assignment(row)
    ids = normalize_spec_ids(row.get("spec_ids"), row.get("spec_id"))
    grants = normalize_spec_binding_provenance(row.get("spec_binding_provenance"), spec_ids=ids)
    if row.get("assigned_spec_id") is None and any(
            grant["spec_id"] == assigned and grant["provenance"] not in EXPLICIT_GRANTS
            for grant in grants):
        assigned = None
    return {grant["spec_id"] for grant in grants if grant["provenance"] in EXPLICIT_GRANTS} | (
        {assigned} if assigned else set())


# Grantor classes that independently commission release responsibility. Self-attachment,
# inherited context and an unverifiable legacy attach confer working attendance at most.
RELEASE_GRANTORS = frozenset({"operator", "desk", "lane_lead", "parent", "scheduler", "legacy_spawn"})


def grant_class(row, grant):
    """The grantor class recorded at issue, or the class a legacy grant can still prove."""
    if grant["provenance"] not in EXPLICIT_GRANTS:
        return "context"
    if grant.get("grantor_class"):
        return grant["grantor_class"]
    stream = row.get("stream_id") or f"{row.get('host')}:{row.get('session_name')}"
    if grant["granting_principal"] == stream:
        return "self"
    if grant["provenance"] == "spawn_explicit":
        return "legacy_spawn"
    return "operator" if grant["granting_principal"] == "operator" else "legacy_attach"


def grantor_conn(conn, auth, grantee, spec, *, spawn_parent=None):
    """(principal, class, generation) from the authenticated caller, validated when the grant is issued."""
    from store_lifecycle_authority import _actor
    from store_work_index import effective_membership_conn
    from work_item_tracking import item_lead_conn

    kind, actor, generation = _actor(auth or {})
    if kind == "operator":
        return "operator", "operator", None
    if kind != "seat":
        service = (auth or {}).get("service_actor") if (auth or {}).get("service_authenticated") else None
        return (str(service), "scheduler" if service == "daemon:scheduler" else "service", None) if service else (
            "unauthenticated", "unauthenticated", None)
    if actor == grantee:
        return actor, "self", generation
    try:
        desk = attendance_desk_conn(conn)
    except ValueError:
        desk = None
    if desk and (actor, generation) == desk:
        return actor, "desk", generation
    if item_lead_conn(conn, spec, effective_membership_conn(conn, spec_ids=[spec])) == (actor, generation):
        return actor, "lane_lead", generation
    return actor, "parent" if actor == spawn_parent else "peer", generation


def release_grant(row, grant):
    """An independent grant issued to a lead or nexus role; a later role change confers nothing."""
    if grant.get("release_withheld") or grant_class(row, grant) not in RELEASE_GRANTORS:
        return False
    if "grantee_role" in grant:
        return grant["grantee_role"] in LEAD_ROLES
    # A classed grant without the grantee's role is ambiguous. A legacy spawn grant counts only
    # while no post-hoc role change is recorded for the seat.
    return not grant.get("grantor_class") and not row.get("_role_set")


def release_ids(row):
    """Items this lead or nexus was independently commissioned to release; planners certify none."""
    if row.get("role") not in LEAD_ROLES:
        return set()
    ids = normalize_spec_ids(row.get("spec_ids"), row.get("spec_id"))
    return {grant["spec_id"] for grant in normalize_spec_binding_provenance(row.get("spec_binding_provenance"), spec_ids=ids)
            if release_grant(row, grant)}


def release_cause_conn(conn, stream, generation, spec):
    """None while this exact seat generation's grant for the item confers release, else why not.

    The one eligibility rule for certification, handoff, resume and regrant. It reads the seat's
    recorded role history, so a legacy grant on a seat whose role was changed after spawn confers
    nothing, and the durable transfers, so a handed-off generation never regains the item.
    """
    row = _session(conn, stream)
    if not row or row.get("session_generation") != generation:
        return "generation_changed"
    row["_role_set"] = conn.execute("SELECT 1 FROM v2_session_role WHERE host=? AND session_name=?",
                                    (row["host"], row["session_name"])).fetchone() is not None
    if spec not in release_ids(row):
        return "not_granted"
    # A true handoff moves the grant for good; closing or detaching the successor cannot return it.
    if conn.execute("SELECT 1 FROM v2_release_transfers WHERE spec_id=? AND from_stream_id=? AND from_generation=?",
                    (spec, stream, generation)).fetchone():
        return "handed_off"
    for other in attendance_rows_conn(conn, [spec]):
        if other["stream_id"] != stream and any(
                grant.get("spec_id") == spec and grant.get("carried_from") == stream
                and grant.get("carried_generation") == generation for grant in held_grants(other)):
            return "handed_off"
    return None


def successor_grant(grant, role, cause):
    """A held grant as a successor generation holds it after a handoff or resume. A legacy grant
    records the role it was proved under; a grant its source could not release keeps attendance
    but carries `release_withheld` until a fresh eligible commission replaces it."""
    successor = dict(grant)
    if "grantee_role" not in successor:
        successor["grantee_role"] = "" if cause else str(role or "")
    successor.pop("release_withheld", None)
    return {**successor, **({"release_withheld": cause} if cause else {})}


def successor_grants_conn(conn, stream, generation, grants, role):
    """Each explicit grant of this source generation as its successor generation may hold it."""
    return [successor_grant(grant, role, release_cause_conn(conn, stream, generation, grant["spec_id"]))
            if isinstance(grant, dict) and grant.get("provenance") in EXPLICIT_GRANTS and grant.get("spec_id")
            else grant for grant in grants or []]


# A carried grant keeps these keys from its source, then names its own item and hop.
CARRIED_KEYS = ("provenance", "granting_principal", "granted_at", "grantor_generation", "grantee_role")
CARRY_HOP_KEYS = ("spec_id", "grantor_class", "carried_from", "carried_generation")


def settle_spawn_grants_conn(conn, provenance, reads):
    """Complete the grants a spawn binding leaves pending: the grantor class of each fresh
    commission, from the authenticated caller, and the release right of each carried grant,
    judged on its source generation. A spawn settles on the writer; schedule admission, which
    only records the result, may settle on the feature reader."""
    settled = [dict(entry) for entry in provenance]
    for index, kind, spec in reads["items"]:
        entry = settled[index]
        if kind == "carry":
            cause = release_cause_conn(conn, reads["source"], reads["source_generation"], spec)
            settled[index] = {**successor_grant({key: entry[key] for key in CARRIED_KEYS if key in entry},
                                                reads["source_role"], cause),
                              **{key: entry[key] for key in CARRY_HOP_KEYS}}
        else:
            principal, grantor, generation = grantor_conn(conn, reads["auth"], reads["grantee"], spec,
                                                          spawn_parent=reads["spawn_parent"])
            settled[index] = {"spec_id": entry["spec_id"], "provenance": entry["provenance"],
                              "granting_principal": principal, "granted_at": entry["granted_at"],
                              "grantor_class": grantor, "grantee_role": entry["grantee_role"],
                              **({"grantor_generation": generation} if generation else {})}
    return settled


def stale_spawn_grant_conn(conn, provenance, reads, resume=None):
    """True when a decision this spawn made before its intent write no longer holds inside it.

    Only decisions the spawn is making are rechecked, never historical hops: each fresh
    commission's grantor, each grant a handoff is carrying now, against its actual source, and
    on a native resume each grant's release right for the resumed seat's immediately prior
    generation. A grant recorded as withheld claimed no release and needs no recheck."""
    entries = provenance or []
    for index, kind, spec in (reads or {}).get("items", ()):
        entry = entries[index] if index < len(entries) and isinstance(entries[index], dict) else {}
        if kind == "carry":
            if (entry.get("carried_from") == reads["source"] and not entry.get("release_withheld")
                    and release_cause_conn(conn, reads["source"], reads["source_generation"], spec) is not None):
                return True
        elif entry.get("spec_id") == spec and not entry.get("carried_from"):
            principal, grantor, generation = grantor_conn(conn, reads["auth"], reads["grantee"], spec,
                                                          spawn_parent=reads["spawn_parent"])
            if (principal, grantor, generation or None) != (
                    entry.get("granting_principal"), entry.get("grantor_class"), entry.get("grantor_generation") or None):
                return True
    if resume:
        # Recompute the resume's rights against that exact prior holder, before the reopen retires
        # its role history, and compare eligibility with the rights the spawn prepared.
        stream, generation = resume
        prior = _session(conn, stream)
        if not prior or prior.get("session_generation") != generation:
            return True
        rights = successor_grants_conn(conn, stream, generation, normalize_spec_binding_provenance(
            prior.get("spec_binding_provenance"), spec_ids=prior.get("spec_ids")), prior.get("role"))

        def eligible(grants):
            return {grant["spec_id"]: not grant.get("release_withheld") for grant in grants
                    if isinstance(grant, dict) and grant.get("provenance") in EXPLICIT_GRANTS}
        if eligible(rights) != eligible(entries):
            return True
    return False


def held_grants(row):
    raw = row.get("spec_binding_provenance")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    return [grant for grant in raw or [] if isinstance(grant, dict)]


def item_seat(row, stream, desk=None):
    from assistant_policy import AssistantPolicy

    return (row.get("status", "open") == "open" and not row.get("presumed_dead_at")
            and (stream, row.get("session_generation")) != desk
            and row.get("provider") != "composite" and not stream.endswith(":assistant")
            and not AssistantPolicy(None, "").protects(row))


def seat_live(row):
    """The current generation's persisted liveness."""
    return bool(row.get("session_generation")
                and row.get("status", "open") == "open" and not row.get("presumed_dead_at")
                and row.get("pane_status") == "pane_alive" and row.get("offline_since_ts") is None)


def reported_owner(row, spec):
    """Atlas and fleet coverage only. A planner does not acquire lead permissions."""
    return row.get("role") in LEAD_ROLES or (
        row.get("role") == "planner" and effective_assignment(row) == spec)


def item_lead_live(row):
    """Qualify a lead using the current generation's persisted liveness."""
    return row.get("role") in LEAD_ROLES and seat_live(row)


def attendance_desk_conn(conn):
    from store_lifecycle_authority import configured, front_desk_principal

    desk = front_desk_principal(conn, configured(conn))
    return (desk["stream_id"], desk["session_generation"]) if desk else None


def attendance_rows_conn(conn, specs=None, *, include_unbound=False):
    """Open seats that lead, or claim an item. With `specs`, only seats that may claim one of those items."""
    if include_unbound:
        where, params = "1", ()
    elif specs is None:
        where, params = ("(s.role IN ('lead','nexus') OR s.assigned_spec_id IS NOT NULL "
                         "OR s.spec_id IS NOT NULL OR s.spec_ids IS NOT NULL)"), ()
    else:
        # A keyed superset; the caller still reads each row's real claims through attendance_ids.
        specs = list(dict.fromkeys(specs))[:200]
        where = "(" + " OR ".join("s.assigned_spec_id=? OR s.spec_id=? OR s.spec_ids LIKE ?" for _ in specs) + ")" if specs else "0"
        params = tuple(value for spec in specs for value in (spec, spec, f"%{spec}%"))
    for raw in conn.execute(
            "SELECT s.host,s.session_name,s.role,s.status,s.provider,s.pane_status,s.offline_since_ts,"
            "s.presumed_dead_at,s.spec_id,s.spec_ids,s.assigned_spec_id,s.spec_binding_provenance,"
            "s.visibility,s.parent_stream_id,s.status_card,"
            "g.generation AS session_generation FROM sessions s "
            "LEFT JOIN v2_session_generations g USING(host,session_name) WHERE s.status='open' AND " + where, params):
        row = dict(raw)
        row["stream_id"] = f"{row['host']}:{row['session_name']}"
        yield row



def item_seats_conn(conn, spec_id):
    desk = attendance_desk_conn(conn)
    return sorted(
        ({"stream_id": row["stream_id"], "role": row["role"]}
         for row in attendance_rows_conn(conn)
         if item_seat(row, row["stream_id"], desk) and spec_id in attendance_ids(row)),
        key=lambda seat: seat["stream_id"],
    )

def attendance_conn(conn) -> Attendance:
    try:
        desk, unknown = attendance_desk_conn(conn), False
    except ValueError:
        desk, unknown = None, True
    owners, uncertain, eligible = {}, {}, []
    for row in attendance_rows_conn(conn):
        stream = row["stream_id"]
        if (row.get("role") not in LEAD_ROLES or row.get("pane_status") == "pane_dead"
                or not item_seat(row, stream, desk)):
            continue
        ids = attendance_ids(row)
        known_live = not unknown and item_lead_live(row)
        for identity in ids:
            (owners if known_live else uncertain).setdefault(identity, []).append(stream)
        if known_live and not ids:
            eligible.append(stream)
    return Attendance(owners, uncertain, sorted(eligible), desk[0] if desk else "")

def managed_seat_conn(conn, stream, generation, desk_stream):
    """An exact open-lane binding, item attendance, or desk ancestry."""
    row = _session(conn, stream)
    if not row or row["status"] != "open" or row["session_generation"] != generation:
        return False
    from store_work_lanes import lane_executor_conn
    lane = conn.execute("SELECT * FROM v2_assistant_composite_lanes WHERE work_state IN ('active','paused','blocked') "
                        "AND bound_stream_id=? AND bound_generation=? LIMIT 1", (stream, generation)).fetchone()
    if lane and (not lane["accountable_thread_id"] or lane_executor_conn(conn, lane)):
        return True
    if item_seat(row, stream, attendance_desk_conn(conn)) and attendance_ids(row):
        return True
    visited = {stream}
    parent = row.get("parent_stream_id")
    while parent and parent not in visited:
        if parent == desk_stream:
            return True
        visited.add(parent)
        ancestor = _session(conn, parent)
        parent = ancestor.get("parent_stream_id") if ancestor else None
    return False


def assigned_owners_conn(conn, *, exclude: str | None = None) -> dict[str, list[str]]:
    owners = attendance_conn(conn).owners
    return {identity: remaining for identity, streams in owners.items()
            if (remaining := sorted(set(streams) - {exclude}))}


def record_attendance_cause(conn, spec, stream, generation, role, gate, cause):
    # Retain the latest observation per item and gate for the daily fallback.
    conn.execute("INSERT INTO v2_work_attendance_causes "
                 "(spec_id,gate,stream_id,generation,seat_role,cause,observed_at) VALUES (?,?,?,?,?,?,?) "
                 "ON CONFLICT(spec_id,gate) DO UPDATE SET stream_id=excluded.stream_id,"
                 "generation=excluded.generation,seat_role=excluded.seat_role,cause=excluded.cause,"
                 "observed_at=excluded.observed_at",
                 (spec, gate, stream, generation, role, cause, datetime.now(timezone.utc).isoformat()))


def commission_ownership_conn(conn, spec, auth, small, deadline):
    observation = _observation(conn, _state_conn(conn), spec)
    attendance = attendance_conn(conn)
    if observation["known"] and (attendance.owners.get(spec) or
            (not small and observation["status"] not in {"ready_for_dev", "in_progress"})):
        return None
    cause = ("source_unverified" if not observation["known"] else
             "seat_liveness_unverified" if attendance.uncertain.get(spec) else None)
    if time.monotonic() >= deadline:
        cause = "store_timeout"
    if cause:
        actor = _session(conn, auth.get("stream_id")) or {}
        with conn:
            record_attendance_cause(conn, spec, auth.get("stream_id"), auth.get("session_generation"),
                                    actor.get("role"), "commission", cause)
        return cause
    return "owner_required"


def departure_conn(conn, stream, generation, changes, gate, *, observation_available=True,
                   recovery=None, deadline=None, allow_last_owner=False, automatic=False):
    """Under the session graph fence, check only attendance this action removes.

    An `automatic` close is put off when an item is unread or unverified."""
    from sessions import VerbError
    row = _session(conn, stream)
    if not row or row["status"] != "open" or row["session_generation"] != generation:
        return []
    # Most departures and binding updates concern helpers with no attendance.
    if not row.get("assigned_spec_id") and not row.get("spec_id") and not normalize_spec_ids(row.get("spec_ids")):
        return []
    attendance = attendance_conn(conn)
    if row.get("role") not in LEAD_ROLES or stream == attendance.desk or not item_seat(row, stream):
        return []
    ids = attendance_ids(row)
    if changes is not None:
        next_row = {**row, **changes}
        if next_row.get("role") in LEAD_ROLES and item_seat(next_row, stream):
            ids -= attendance_ids(next_row)
    refused, warnings = [], []
    if not ids:
        return []
    state = _state_conn(conn)
    for spec in sorted(ids):
        other = set(attendance.owners.get(spec, ())) - {stream}
        if other:
            continue
        observation = _observation(conn, state, spec)
        from work_owed import observation_covers
        available = observation_covers(observation_available, spec)
        if available and observation["known"] and observation["status"] != "in_progress":
            continue
        if allow_last_owner and available and observation["known"] and not recovery:
            warnings.append({"kind": "attendance", "spec_id": spec, "generation": generation, "gate": gate,
                             "status": "warning", "cause": "last_owner"})
            continue
        unread = not available or not observation["known"]
        cause = None if automatic and unread else recovery
        if cause is None and deadline is not None and time.monotonic() >= deadline:
            cause = "store_timeout"
        if cause is None and unread:
            cause = "source_unverified"
        if not cause and (stream not in attendance.owners.get(spec, ()) or attendance.uncertain.get(spec)):
            cause = "seat_liveness_unverified"
        context = {**observation, "spec_id": spec, "stream_id": stream, "session_generation": generation}
        if not cause:
            successor = next((seat for seat in attendance.successors if seat != stream), None)
            commands = disposition_commands(context, pause_for_owner=True,
                                            successors=[successor] if successor else [])
            if commands:
                refused.append({"spec_id": spec, "expected_generation": generation, "next_commands": commands})
                continue
            cause = "disposition_revisions_unverified"
        warnings.append({"kind": "attendance", "spec_id": spec, "generation": generation, "gate": gate,
                         "status": "unknown" if not recovery else "recovery", "cause": cause})
    unverified = [entry for entry in warnings if entry["cause"] != recovery] if automatic else []
    if unverified:
        with conn:  # Committed here: the raise rolls the caller's transaction back.
            for entry in unverified:
                record_attendance_cause(conn, entry["spec_id"], stream, generation, row.get("role"),
                                        "automatic_close", entry["cause"])
        raise VerbError("work_state_unverified", "The seat stays open: could not verify the state of "
                        + ", ".join(entry["spec_id"] for entry in unverified) + ".",
                        cause=",".join(sorted({entry["cause"] for entry in unverified})))
    if refused:
        raise VerbError("work_last_owner", "Keep an attending owner on " + ", ".join(item["spec_id"] for item in refused)
                        + ". Assign a live successor or record a truthful disposition and retry.",
                        expected_generation=generation, items=refused)
    for entry in warnings:
        record_attendance_cause(conn, entry["spec_id"], stream, generation, row.get("role"), gate, entry["cause"])
    return warnings


def analysis_return(record):
    """A verified desk owner or the accepted, complete Next action."""
    import re
    member = record.get("member") or {}
    if (member.get("observation") or {}).get("quality") != "fresh":
        return False
    if record.get("analysis_desk"):
        return True
    plan = re.fullmatch(r"When ([^,\n]+), ([^,\n]+?) will (.+)", member.get("next_action_text") or "")
    if not plan:
        return False
    trigger, receiver, action = (part.strip(" .") for part in plan.groups())
    return bool(trigger and action and re.fullmatch(
        r"(?:[A-Z][\w.-]*(?: [A-Z][\w.-]*)*|front desk|(?:[\w-]+ )?lead|release owner)", receiver)
        and receiver.lower() not in {"agents", "agent", "someone", "tbd", "unknown", "none"})


def require_start(conn, spec):
    from lane_execution import held_specs
    from sessions import VerbError
    if spec and (reason := held_specs(conn).get(spec)):
        lane, state = reason
        remedy = "reopen and unpark" if state == "closed" else "unpark"
        raise VerbError("work_lane_" + state, f"{lane} is {state}. Ask the front desk to {remedy} before starting.",
                        lane_id=lane, spec_id=spec, retryable=True)


def require_analysis_custody(conn, source, successor=None):
    """A tag retained after unassignment is not an executing receiver."""
    import json
    from sessions import VerbError
    spec = effective_assignment(source)
    if not spec:
        return
    if (effective_assignment(successor) == spec and successor.get("status") == "open"
            and successor.get("session_generation") and not successor.get("presumed_dead_at")
            and successor.get("pane_status") != "pane_dead" and successor.get("offline_since_ts") is None):
        return
    raw = conn.execute("SELECT record_json FROM v2_work_item_observations WHERE spec_id=?", (spec,)).fetchone()
    if not raw:
        return
    record = json.loads(raw[0])
    if (record.get("last_good") or record["member"]).get("status") != "analysis":
        return
    if _state_conn(conn).get("available") and analysis_return(record):
        return
    for seat in attendance_rows_conn(conn, [spec]):
        if ((seat["host"], seat["session_name"]) != (source["host"], source["session_name"])
                and effective_assignment(seat) == spec and item_lead_live(seat)):
            return
    raise VerbError("work_analysis_owner_required", "Assign a current receiver or record a Next action "
                    "with a trigger, receiver and action before detaching.", spec_id=spec)
