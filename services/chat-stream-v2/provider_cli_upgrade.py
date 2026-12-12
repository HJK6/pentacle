"""One durable fleet CLI upgrade operation per provider.

The pin moves only at promotion. While an operation is open, a cell it rolled
is admitted on the candidate release; every other cell stays on the active pin.
"""
from __future__ import annotations

import json

KEY = "provider_cli.upgrade:"
RECEIPT = "provider-cli-upgrade:"
PROVIDERS = ("claude", "codex")
TERMINAL = frozenset({"done", "rolled_back", "failed_before_mutation", "abandoned"})
CANARY_MARKER = "_provider_cli_upgrade_canary"
SERVICE_ACTOR = "daemon:provider-cli-upgrade"
# Server-set or catalog fields that a sealed request does not carry.
_UNSEALED = frozenset({"catalog_version", "request_id", "objective_source"})


def record(conn, provider):
    row = conn.execute("SELECT v FROM kv WHERE k=?", (KEY + provider,)).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row[0])
        if not isinstance(value, dict) or value.get("provider") != provider:
            raise ValueError()
        return value
    except (TypeError, ValueError):
        from provider_accounts import AccountError
        raise AccountError("provider_cli_upgrade_corrupt", provider=provider) from None


def is_open(value):
    return value is not None and value.get("state") not in TERMINAL


def wire_fields(message):
    return {k: v for k, v in message.items() if not str(k).startswith("_") and k not in _UNSEALED}


def canary_admits(conn, message, now, *, host, session_name, binding=None):
    """The one sealed canary request of an open operation, under that operation's own live hold."""
    if not isinstance(message, dict):
        return None
    operation_id = message.get(CANARY_MARKER)
    if not isinstance(operation_id, str) or not operation_id:
        return None
    from store import hold_view
    for provider in PROVIDERS:
        try:
            value = record(conn, provider)
        except Exception:  # noqa: BLE001 - a corrupt record never admits
            continue
        if not is_open(value) or value.get("operation_id") != operation_id:
            continue
        canary = value.get("canary")
        if (not isinstance(canary, dict) or canary.get("host") != host or message.get("host") != host
                or canary.get("session_name") != session_name or wire_fields(message) != canary.get("request")):
            return None
        held = hold_view(conn.execute("SELECT * FROM v2_spawn_admission_hold WHERE host=?", (host,)).fetchone())
        if held is None or held != canary.get("hold") or float(held["held_until"]) <= now:
            return None
        if binding is not None and (binding.get("host") != host or binding.get("provider") != provider
                                    or binding.get("alias") != canary.get("account")
                                    or binding.get("generation") != canary.get("generation")):
            return None
        return value
    return None


def sealed_choice(conn, message, alias):
    """The account choice of an open operation's sealed canary, and nothing else."""
    operation_id = message.get(CANARY_MARKER)
    for provider in PROVIDERS:
        try:
            value = record(conn, provider)
        except Exception:  # noqa: BLE001 - a corrupt record never authorizes
            continue
        canary = (value or {}).get("canary") or {}
        if (is_open(value) and value.get("operation_id") == operation_id and canary.get("account") == alias
                and wire_fields(message) == canary.get("request")):
            return True
    return False


def canary_auth():
    return {"service_authenticated": True, "service_actor": SERVICE_ACTOR}


def cell_key(host, account):
    return host + ":" + account


def effective(conn, provider, active):
    """Active pin with this provider's entry replaced by the open candidate, revision + 1."""
    value = record(conn, provider)
    if not is_open(value) or not value.get("candidate"):
        return None
    if active["providers"][provider] != value.get("base"):
        return None
    from _shared.provider_cli_release import validate
    return validate({**active, "revision": active["revision"] + 1,
                     "providers": {**active["providers"], provider: value["candidate"]}})


def candidate_pin(conn, binding, active):
    """The effective pin for a binding this open operation rolled, else None."""
    value = record(conn, binding.provider)
    if not is_open(value):
        return None
    cell = (value.get("cells") or {}).get(cell_key(binding.host, binding.alias)) or {}
    if binding.generation not in (cell.get("candidate_generations") or []):
        return None
    pin = effective(conn, binding.provider, active)
    if pin is None:
        return None
    from _shared.provider_cli_release import version
    entry = pin["providers"][binding.provider]
    try:
        observed = version(binding.provider, binding.version)
    except ValueError:
        return None
    if observed != entry["version"] or not any(
            a["native_sha256"] == binding.executable_sha256 for a in entry["artifacts"].values()):
        return None
    return pin


def save(conn, value):
    from _shared.provider_cli_release import canonical
    conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (KEY + value["provider"], canonical(value)))
