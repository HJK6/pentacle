"""Generation-fenced bulk closure for one enrolled provider pool."""
import json

from account_pool_control import pool_key, read
from provider_accounts import AccountError
from sessions import VerbError
from store_lifecycle_authority import configured, front_desk_principal
from store_specs import _row


def same_pool(row, provider, pool):
    binding = row.get("account_binding") or {}
    return (binding.get("provider"), binding.get("pool_id")) == (provider, pool)


def ancestors(stream, rows):
    seen = {stream}
    while (parent := (rows.get(stream) or {}).get("parent_stream_id")) in rows:
        if parent in seen:
            raise AccountError("account_close_graph_cycle")
        yield parent
        seen.add(parent)
        stream = parent


def close_snapshot(runtime, accounts, provider, pool, auth):
    runtime._control_authorizer(auth)(accounts.conn)
    if not accounts.conn.execute(
        "SELECT 1 FROM v2_account_bindings WHERE provider=? AND pool_id=? LIMIT 1", (provider, pool),
    ).fetchone():
        raise AccountError("account_pool_unknown")
    rows = [_row(row) for row in accounts.conn.execute(
        "SELECT s.host,s.session_name,s.title,s.spec_id,s.parent_stream_id,s.account_binding,"
        "g.generation AS session_generation FROM sessions s "
        "LEFT JOIN v2_session_generations g USING(host,session_name) WHERE s.status='open'"
    )]
    exempt = runtime._cap_exemptions_conn(accounts.conn)
    return {row["stream_id"]: row for row in rows}, exempt, read(accounts, pool_key(provider, pool))


def _response_row(row):
    return {key: row.get(key) for key in
            ("stream_id", "session_generation", "title", "spec_id", "parent_stream_id")}


async def _preview_close(runtime, row, targets, pending, rows):
    host, stream = row["host"], row["stream_id"]
    if stream in pending:
        return {"outcome": "failed", "code": "close_pending_spawn"}
    server = runtime.server
    if host != runtime.sessions.local_host:
        hosts = runtime.sessions.hosts
        if hosts is None or not hosts.known(host):
            return {"outcome": "failed", "code": "unsupported_host"}
        if not await hosts.probe_once(host):
            return {"outcome": "failed", "code": "ssh_unreachable"}
        state = await hosts.tmux_for(host).session_state(row["session_name"])
        if state not in {"alive", "gone"}:
            return {"outcome": "failed", "code": "ssh_unreachable"}
    else:
        tmux = runtime.sessions.tmux
        if not (tmux and await tmux.has_session(row["session_name"])):
            probe = getattr(tmux, "session_state", None)
            if not probe or await probe(row["session_name"]) not in {"alive", "gone"}:
                return {"outcome": "failed", "code": "local_liveness_unproven"}
    survivors = [child for child in rows.values()
                 if child.get("parent_stream_id") == stream and child["stream_id"] not in targets]
    if not survivors:
        return {"outcome": "closed", "transferred_children": []}
    if not server.sessions.assistant.front_desk_mode:
        return {"outcome": "failed", "code": "close_live_children"}
    try:
        desk = await runtime.store.read_feature(lambda conn: front_desk_principal(conn, configured(conn)))
    except VerbError as exc:
        return {"outcome": "failed", "code": exc.code}
    if not desk:
        return {"outcome": "failed", "code": "close_live_children"}
    if stream == desk["stream_id"] or stream in ancestors(desk["stream_id"], rows):
        return {"outcome": "failed", "code": "reparent_cycle"}
    return {"outcome": "closed", "transferred_children": sorted(child["stream_id"] for child in survivors)}


async def _close_target(runtime, row, provider, pool, keep, message, actor):
    stream = row["stream_id"]
    generation = row["session_generation"]
    def recheck(accounts, current):
        runtime._control_authorizer(message["_auth_context"])(accounts.conn)
        if not current or current["status"] != "open" or current["session_generation"] != generation:
            raise VerbError("account_close_generation_changed", "This seat is no longer the selected generation")
        exempt = runtime._cap_exemptions_conn(accounts.conn)
        if not same_pool(current, provider, pool) or (stream, generation) in exempt:
            raise VerbError("account_close_target_changed", "This seat no longer matches the selected account targets")
        return exempt

    async def guard(current):
        exempt = await runtime.run(lambda accounts: recheck(accounts, current))
        if await runtime.sessions._pending_child_spawns(stream):
            raise VerbError("close_pending_spawn", "Settle the pending child spawn and retry the account close")
        for child in await runtime.store.children_of(stream):
            if (child["stream_id"] not in keep
                    and (child["stream_id"], child["session_generation"]) not in exempt
                    and same_pool(child, provider, pool)):
                raise VerbError("account_close_target_set_changed", "An open target child must close first")

    operator = "principal" in actor
    attribution = {
        "actor_kind": "operator" if operator else "primary",
        "closed_by": actor.get("principal") or actor["stream_id"],
        "auth_kind": "operator" if operator else "seat",
        "request_id": message.get("request_id"),
    }
    try:
        result = await runtime.sessions.close(
            row["host"], row["session_name"], reason=message["reason"], expected_generation=generation,
            close_kind="account_control", allow_absent_pane=True, admission_guard=guard, attribution=attribution,
        )
    except (AccountError, VerbError) as exc:
        return {"outcome": "failed", "code": exc.code if isinstance(exc, VerbError) else str(exc)}
    if not result.get("closed"):
        return {"outcome": "failed", "code": result.get("reason") or "account_close_failed"}
    return {"outcome": "closed",
            "transferred_children": [item["stream_id"] for item in result.get("transferred_children", [])]}


async def close_seats(runtime, message, actor):
    provider, pool = message.get("provider"), message.get("pool_id")
    keep, dry_run, reason = message.get("keep", []), message.get("dry_run", False), message.get("reason")
    if ("account" in message or any(not isinstance(value, str) or not value.strip() or len(value) > 1024
            for value in (provider, pool, reason)) or type(dry_run) is not bool
            or not isinstance(keep, list) or any(not isinstance(stream, str) for stream in keep)):
        raise AccountError("account_request_invalid")
    keep = set(keep)
    async with runtime.close_seats_lock:
        auth = message.get("_auth_context") or {}
        rows, exempt, control = await runtime.run(
            lambda a: close_snapshot(runtime, a, provider, pool, auth),
        )
        selected = {stream: row for stream, row in rows.items() if same_pool(row, provider, pool)}
        if keep - selected.keys():
            error = AccountError("account_close_invalid_keep")
            error.detail = "Every kept stream must be open and bound to the selected account."
            raise error
        outcomes = {}
        for stream, row in selected.items():
            if stream in keep:
                outcomes[stream] = {"outcome": "kept"}
            elif (stream, row["session_generation"]) in exempt:
                outcomes[stream] = {"outcome": "exempt"}
        targets = selected.keys() - outcomes.keys()
        ancestry = {stream: tuple(ancestors(stream, rows)) for stream in targets}
        ordered = sorted(targets, key=lambda stream: (-len(ancestry[stream]), stream))
        pending = set()
        if dry_run:
            for reservation in await runtime.store.reservations(include_expired=True):
                payload = reservation.get("payload")
                if isinstance(payload, str):
                    payload = json.loads(payload)
                pending.add(((payload or {}).get("open_fields") or {}).get("parent_stream_id"))
        for stream in ordered:
            if stream in outcomes:
                continue
            row = selected[stream]
            if dry_run:
                try:
                    result = await _preview_close(runtime, row, targets, pending, rows)
                except VerbError as exc:
                    result = {"outcome": "failed", "code": exc.code}
            else:
                result = await _close_target(runtime, row, provider, pool, keep, message, actor)
            outcomes[stream] = result
            if result["outcome"] == "failed":
                for ancestor in ancestry[stream]:
                    if ancestor in targets:
                        outcomes.setdefault(ancestor, {
                            "outcome": "failed", "code": "account_close_descendant_failed", "descendant": stream,
                        })
        restricted = bool(control and control["blocked"])
        response = {
            "type": "account.ok", "provider": provider, "pool_id": pool, "dry_run": dry_run,
            "restricted": restricted, "failed": any(item["outcome"] == "failed" for item in outcomes.values()),
            "warning": None if restricted else "The account is unrestricted. Agents may respawn on it.",
            "seats": [{**_response_row(selected[stream]), **outcomes[stream]}
                      for stream in (*ordered, *sorted(selected.keys() - targets))],
        }
        if not dry_run:
            from account_notices import SUMMARY, enqueue, exempt as alert_exempt
            from account_store import transaction

            def notify(accounts):
                with transaction(accounts.conn):
                    primary = runtime._primary_pair_conn(accounts.conn)
                    current = read(accounts, pool_key(provider, pool))
                    if current and current["blocked"]:
                        for stream, outcome in outcomes.items():
                            if outcome["outcome"] == "exempt":
                                pair = stream, selected[stream]["session_generation"]
                                alert_exempt(accounts.conn, primary, pair, provider, pool, current["revision"])
                    if primary and primary != (actor.get("stream_id"), actor.get("session_generation")):
                        request = message.get("request_id") or (provider, pool, reason, response["seats"])
                        enqueue(accounts.conn, SUMMARY, (request, provider, pool), primary,
                                f"Account close on {provider}/{pool}. Reason: {reason}.\n"
                                + json.dumps(response, indent=2))

            await runtime.run(notify, settle_on_cancel=True)
        return response
