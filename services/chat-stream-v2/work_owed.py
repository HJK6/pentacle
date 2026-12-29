"""Assignment/disposition history in the existing work-index JSON, on its writer."""
from __future__ import annotations

from collections import Counter
import copy
import hashlib
import json
from pathlib import PurePath
import re
import time
import uuid

from store_specs import effective_assignment, task_owner, _hydrate_spec_row, _row
from store_work_index import _state_conn, save_index_conn, observed_at
from _shared.work_observations import timestamp

STATE_KEY = "_lead_dispositions"


def _registry(state):
    return copy.deepcopy(state.get(STATE_KEY) or {"episodes": {}, "owed": {}})


def disposition_spec_ids_conn(conn):
    """Current episode/debt references, read within the caller's transaction."""
    registry = _registry(_state_conn(conn))
    return {entry["spec_id"] for kind in ("episodes", "owed") for entry in registry[kind].values()}


def _save(conn, state, registry):
    if registry == state.get(STATE_KEY):
        return
    state[STATE_KEY] = registry
    save_index_conn(conn, state)


def _owners(conn):
    """Each item a live lead attends, or a planner's assignment, keyed by item and generation."""
    from work_attendance import LEAD_ROLES, attendance_ids
    owners = {}
    for raw in conn.execute("SELECT s.*,g.generation AS session_generation FROM sessions s "
                            "JOIN v2_session_generations g USING(host,session_name) "
                            "WHERE s.status='open' AND s.role IN ('lead','nexus','planner')"):
        row = _hydrate_spec_row(_row(raw))
        row["stream_id"] = f"{row['host']}:{row['session_name']}"
        from store_work_lanes import fd_backend_conn
        row["_fd_backend"] = fd_backend_conn(conn, row["stream_id"])
        if not task_owner(row):
            continue
        stream = row["stream_id"]
        specs = attendance_ids(row) if row.get("role") in LEAD_ROLES else {effective_assignment(row)} - {None}
        for spec in sorted(specs):
            key = json.dumps([spec, stream, row["session_generation"]], separators=(",", ":"))
            owners[key] = (spec, stream, row)
    return owners


def observation_covers(available, spec):
    """A targeted refresh is evidence only for the exact items it covered."""
    if isinstance(available, frozenset):
        if spec not in available:
            from sessions import VerbError
            raise VerbError("work_observation_changed", "Attendance changed during refresh. Retry the command.")
        return True
    return available


def _observation(conn, state, spec):
    raw = conn.execute("SELECT record_json FROM v2_work_item_observations WHERE spec_id=?", (spec,)).fetchone()
    record = json.loads(raw[0]) if raw else {}
    member = record.get("member") or {}
    observation = member.get("observation") or {}
    fresh = bool(state.get("available") and observation.get("quality") == "fresh"
                 and record.get("source_hash"))
    return {"known": fresh, "status": member.get("status") if fresh else "unknown",
            "revision": record.get("source_hash") if fresh else None,
            "parked": member.get("parked_declaration") if fresh else None,
            "observed_at": observed_at(state, spec) if fresh else None,
            "title": member.get("title"), "path": record.get("path"),
            "document_revisions": record.get("document_revisions") or {}}


DISPOSITION_STATUSES = {"analysis", "backlog", "ready_for_dev", "blocked", "needs_qa", "waiting", "completed", "deprecated"}


def _advance(episode, observation):
    # A settled accepted status is evidence even on first observation. An active
    # revision invalidates an earlier disposition; uncertainty never clears debt.
    if observation["known"]:
        episode["disposition"] = observation["revision"] if _disposed(episode, observation) else None
        episode["previous"] = observation


def _disposed(episode, observation):
    return bool(observation["known"] and observation["status"] in DISPOSITION_STATUSES)


def reconcile_dispositions_conn(conn, now):
    """Called inside each session/accepted-observation mutation transaction."""
    state = _state_conn(conn)
    registry = _registry(state)
    owners = _owners(conn)
    from release_accountability import record_transfers_conn
    record_transfers_conn(conn, {id(row): row for _, _, row in owners.values()}.values(), now)
    specs = {value[0] for value in owners.values()}
    observations = {}
    from store_watch_wake import _session

    def observed(spec):
        if spec not in observations:
            observations[spec] = _observation(conn, state, spec)
        return observations[spec]

    for key, episode in list(registry["episodes"].items()):
        raw = owners[key][2] if key in owners else _session(conn, episode["closing_stream_id"])
        if (raw and raw["session_generation"] == episode["session_generation"]
                and raw["parent_stream_id"] != episode.get("assignment_parent_stream_id")):
            parent = raw["parent_stream_id"]
            parent_row = _session(conn, parent) if parent else None
            pair = [parent, parent_row["session_generation"] if parent_row else None]
            episode.update(parent_stream_id=parent, parent_generation=pair[1],
                assignment_parent_stream_id=parent,
                front_desk_owned=not parent or pair == registry.get("root"))
        observation = observed(episode["spec_id"])
        _advance(episode, observation)
        if key in owners:
            episode["seat_role"] = owners[key][2].get("role")
            continue
        if episode["spec_id"] not in specs and not _disposed(episode, observation):
            registry["owed"][key] = {**episode, "closed_at": timestamp(now), "owed_id": uuid.uuid4().hex}
        del registry["episodes"][key]
    for key, (spec, stream, row) in owners.items():
        if key not in registry["episodes"]:
            observation = observed(spec)
            parent = row.get("parent_stream_id")
            parent_row = _session(conn, parent) if parent else None
            registry["episodes"][key] = {"spec_id": spec, "closing_stream_id": stream,
                "session_generation": row["session_generation"], "started_at": timestamp(now),
                "seat_role": row.get("role"), "baseline_known": observation["known"], "baseline_revision": observation["revision"],
                "previous": observation, "disposition": None,
                "parent_stream_id": parent, "parent_generation": parent_row["session_generation"] if parent_row else None,
                "assignment_parent_stream_id": parent,
                "front_desk_owned": not bool(parent)}
    for key, debt in list(registry["owed"].items()):
        observation = observed(debt["spec_id"])
        _advance(debt, observation)
        if debt["spec_id"] in specs or _disposed(debt, observation):
            del registry["owed"][key]
    _save(conn, state, registry)


def move_disposition_custody_conn(conn, source, generation, target, target_generation, *, child=None):
    state = _state_conn(conn)
    registry = _registry(state)
    for episode in [*registry["episodes"].values(), *registry["owed"].values()]:
        if (episode.get("parent_stream_id"), episode.get("parent_generation")) != (source, generation):
            continue
        if child and (episode["closing_stream_id"], episode["session_generation"]) != tuple(child):
            continue
        episode.update(parent_stream_id=target, parent_generation=target_generation)
        if child:
            episode.update(assignment_parent_stream_id=target,
                           front_desk_owned=registry.get("root") == [target, target_generation])
    _save(conn, state, registry)


def front_desk_custody_conn(conn, stream, generation):
    """An explicit FD close of an undisposed lead leaves its debt with the FD.

    The episode still becomes owed on close; nothing marks the spec complete.
    """
    state = _state_conn(conn)
    registry = _registry(state)
    root = registry.get("root")
    for episode in registry["episodes"].values():
        if (episode["closing_stream_id"], episode["session_generation"]) == (stream, generation):
            episode["front_desk_owned"] = True
            if root:
                episode.update(parent_stream_id=root[0], parent_generation=root[1])
    _save(conn, state, registry)


def disposition_root_conn(conn, root, now):
    """Use the existing generation-bound digest custody, retaining every debt."""
    state = _state_conn(conn)
    registry = _registry(state)
    prior = registry.get("root")
    if prior and prior != list(root):
        # A front-desk digest folds held members; it resolves the current FD
        # at delivery instead of being replaced.
        conn.execute("UPDATE v2_outbound_notices SET terminal_at=?, "
            "terminal_reason='root_generation_replaced' WHERE kind='lane_digest' "
            "AND recipient_stream_id=? AND delivered_at IS NULL AND terminal_at IS NULL "
            "AND json_extract(metadata,'$.root_generation')=? "
            "AND json_extract(metadata,'$.front_desk_digest') IS NULL", (timestamp(now), *prior))
    for episode in [*registry["episodes"].values(), *registry["owed"].values()]:
        pair = [episode.get("parent_stream_id"), episode.get("parent_generation")]
        if episode.get("front_desk_owned") or (prior and pair == prior) or pair == list(root):
            episode.update(parent_stream_id=root[0], parent_generation=root[1], front_desk_owned=True)
    registry["root"] = list(root)
    _save(conn, state, registry)


def _owed_id(debt):
    if debt.get("owed_id"):
        return debt["owed_id"]
    fields = ("spec_id", "closing_stream_id", "session_generation", "started_at", "closed_at")
    identity = json.dumps([debt[field] for field in fields], separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()[:32]


def _custodian(debt, root):
    if root and debt.get("front_desk_owned"):
        return tuple(root)
    return debt.get("parent_stream_id"), debt.get("parent_generation")


def resolve_owed_conn(conn, msg, auth):
    from sessions import VerbError
    from store_lifecycle_authority import _actor, configured, front_desk_principal
    from store_work_index import effective_membership_conn
    from store_work_lanes import _session_conn
    from work_item_tracking import item_lead_conn
    from work_lane_progress import seat_live

    owed_id, under = msg.get("owed_id"), msg.get("under")
    if not isinstance(owed_id, str) or not re.fullmatch(r"[a-f0-9]{32}", owed_id) or not isinstance(under, str) or not under:
        raise VerbError("work_owed_resolution_invalid", "an owed ID and continuing stream are required")
    kind, actor, generation = _actor(auth)
    caller = _session_conn(conn, actor) if kind == "seat" else None
    if (not seat_live(caller) or caller["session_generation"] != generation
            or auth.get("scoped_principal") or auth.get("dot_principal")):
        raise VerbError("work_owed_unauthorized", "requires a verified current work seat")

    state = _state_conn(conn)
    registry = _registry(state)
    key, debt = next(((key, row) for key, row in registry["owed"].items() if _owed_id(row) == owed_id), (None, None))
    receipt = None
    if debt is None:
        record = conn.execute("SELECT receipt_json FROM v2_work_owed_resolutions WHERE owed_id=?", (owed_id,)).fetchone()
        if record is None:
            raise VerbError("work_owed_not_found", "no owed assignment has this ID")
        prior = json.loads(record[0])
        debt, receipt = prior["custody"], prior["resolution"]

    spec = debt["spec_id"]
    snapshot = effective_membership_conn(conn, spec_ids=[spec])
    member = snapshot["members"].get(spec) or {}
    fresh = snapshot["state"]["available"] and member.get("observation", {}).get("quality") == "fresh"
    lead = item_lead_conn(conn, spec, snapshot) if fresh else None
    try:
        desk = front_desk_principal(conn, configured(conn))
    except ValueError:
        desk = None
    desk_pair = (desk["stream_id"], desk["session_generation"]) if desk else None
    custody = desk_pair if debt.get("front_desk_owned") else _custodian(debt, desk_pair)
    if (actor, generation) not in (custody, lead, desk_pair):
        raise VerbError("work_owed_unauthorized", "requires the current custodian, bound lane lead or front desk")

    if receipt is not None:
        if receipt["continuing_stream_id"] != under:
            raise VerbError("work_owed_resolution_conflict", "this occurrence already names a continuing seat")
        return {"resolution": receipt, "duplicate": True}
    if not fresh or member.get("status") != "in_progress" or not _observation(conn, state, spec)["known"]:
        raise VerbError("work_owed_source_unready", "requires a current in-progress item")
    continuing = _session_conn(conn, under)
    if not seat_live(continuing) or (
            (under, continuing["session_generation"]) != lead and effective_assignment(continuing) != spec):
        raise VerbError("work_owed_continuation_invalid", "name a live seat assigned to the item or its bound lead")

    receipt = {"owed_id": owed_id, "spec_id": spec, "closing_stream_id": debt["closing_stream_id"],
               "closing_generation": debt["session_generation"], "closed_at": debt["closed_at"],
               "continuing_stream_id": under, "continuing_generation": continuing["session_generation"],
               "resolved_by": actor, "resolved_by_generation": generation, "resolved_at": timestamp(time.time()),
               "status": member["status"]}
    custody_fields = ("spec_id", "parent_stream_id", "parent_generation", "front_desk_owned")
    saved = {"resolution": receipt, "custody": {field: debt.get(field) for field in custody_fields}}
    conn.execute("INSERT INTO v2_work_owed_resolutions (owed_id,receipt_json) VALUES (?,?)",
                 (owed_id, json.dumps(saved, separators=(",", ":"))))
    del registry["owed"][key]
    _save(conn, state, registry)
    return {"resolution": receipt, "duplicate": False}


def owed_handlers(store):
    async def resolve(msg):
        return {"type": "work.resolve_owed.ok", **await store._external_work_txn(
            lambda conn: resolve_owed_conn(conn, msg, msg.get("_auth_context") or {}))}

    return {"work.resolve_owed": resolve}


def owed_dispositions_conn(conn, *, now=None, root_binding=None, spec_id=None):
    state = _state_conn(conn)
    registry = _registry(state)
    valid_root = (isinstance(root_binding, (tuple, list)) and len(root_binding) == 2
                  and all(isinstance(value, str) and value for value in root_binding))
    root = root_binding if valid_root else registry.get("root")
    items = []
    for debt in registry["owed"].values():
        if spec_id is not None and debt["spec_id"] != spec_id:
            continue
        observation = _observation(conn, state, debt["spec_id"])
        unknown = not debt["baseline_known"] or not observation["known"]
        parent, parent_generation = _custodian(debt, root)
        stem = PurePath(observation.get("path") or debt["spec_id"].removeprefix("spec_")).name
        items.append({"owed_id": _owed_id(debt), "spec_id": debt["spec_id"], "closing_stream_id": debt["closing_stream_id"],
            "session_generation": debt["session_generation"], "parent_stream_id": parent,
            "parent_generation": parent_generation,
            "started_at": debt["started_at"], "closed_at": debt["closed_at"], "seat_role": debt.get("seat_role"),
            "status": observation["status"], "quality": "unknown" if unknown else "fresh",
            "title": observation.get("title"), "repo": stem.split("__", 1)[0]})
    items.sort(key=lambda item: (item["closed_at"], item["spec_id"], item["closing_stream_id"]))
    unknown = sum(item["quality"] == "unknown" for item in items)
    from store_watch_wake import _fleet_interval
    from release_accountability import pending_closure_conn
    pending = [item for item in pending_closure_conn(conn, lambda spec: _observation(conn, state, spec), now)
               if spec_id is None or item["spec_id"] == spec_id]
    return {"total": len(items), "counts_by_repo": dict(sorted(Counter(i["repo"] for i in items).items())),
            "shipped_pending_closure": pending,
            "unknown_count": unknown, "quality": "degraded" if unknown or not state.get("available") else "fresh",
            "digest_delivery": "enabled" if _fleet_interval("PENTACLE_LANE_DIGEST_S", 1800) else "disabled",
            "query": "agent-orch work owed --json", "items": items}


def _close_obligations(conn, stream, generation, *, pending_only=True, observation_available=True):
    """Current assignment plus unresolved history of this exact generation."""
    state = _state_conn(conn)
    owners = _owners(conn)
    own = {spec for spec, sid, row in owners.values()
           if sid == stream and row["session_generation"] == generation}
    registry = _registry(state)
    own.update(episode["spec_id"] for kind in ("episodes", "owed") for episode in registry[kind].values()
               if (episode["closing_stream_id"], episode["session_generation"]) == (stream, generation))
    for spec in sorted(own):
        successor = any(other_spec == spec and sid != stream for other_spec, sid, _ in owners.values())
        observation = _observation(conn, state, spec)
        if not observation_covers(observation_available, spec):
            observation = {**observation, "known": False, "status": "unknown", "revision": None}
        if not pending_only or (not successor and not _disposed({}, observation)):
            yield {"spec_id": spec, "stream_id": stream, "session_generation": generation, **observation}


def owes_on_close_conn(conn, stream, generation):
    return next(_close_obligations(conn, stream, generation), None) is not None


def lead_close_context_conn(conn, stream, generation, *, pending_only=True, observation_available=True):
    return next(_close_obligations(conn, stream, generation, pending_only=pending_only,
                                  observation_available=observation_available), None)


def lead_close_contexts_conn(conn, stream, generation, *, observation_available=True):
    return list(_close_obligations(conn, stream, generation, observation_available=observation_available))


def disposition_commands(context, *, pause_for_owner=False, successors=None):
    """Recovery uses the observed two-document revisions, never a move override."""
    import shlex
    folder = PurePath(context.get("path") or "/memory/work/in_progress/item")
    stem = folder.name
    root = folder.parents[2] if len(folder.parents) >= 3 else PurePath("/memory")
    client = str(root / "scripts/memory_client.py")
    expected = {f"work/{folder.parent.name}/{stem}/{name}": revision
                for name, revision in context["document_revisions"].items()}
    move = {"item_id": context["spec_id"], "status": "backlog", "expected": expected,
            "requesting_stream_id": context["stream_id"],
            "reason": "<reason for disposition>", "next_action": "<resume action>"}
    if pause_for_owner:
        # The publisher client supplies the identity of whoever chooses to pause.
        move.pop("requesting_stream_id")
        move.update(status="ready_for_dev", reason="Execution is paused pending a live implementation owner.",
                    next_action=f"Assign a live implementation lead to {context['spec_id']} before resuming.")
    commands = []
    if len(expected) != 2 and not pause_for_owner:
        commands.extend(f"python3 {shlex.quote(client)} read <<'JSON'\n"
                        + json.dumps({"path": f"work/{folder.parent.name}/{stem}/{name}"}) + "\nJSON"
                        for name in ("spec.md", "summary.md"))
    if len(expected) == 2 and (not pause_for_owner or set(context["document_revisions"]) == {"spec.md", "summary.md"}):
        commands.append(f"python3 {shlex.quote(client)} move <<'JSON'\n" + json.dumps(move) + "\nJSON")
        if pause_for_owner:
            blocked = {**move, "status": "blocked", "reason": "<reason work cannot proceed>"}
            commands.append(f"python3 {shlex.quote(client)} move <<'JSON'\n" + json.dumps(blocked) + "\nJSON")
    if successors is None:
        commands.append(f"agent-orch spec assign <successor> {context['spec_id']}")
    else:
        commands.extend(shlex.join(["agent-orch", "spec", "assign", stream, context["spec_id"]])
                        for stream in successors)
    return commands
