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


def canary_request(provider, host, account, model, effort, token):
    """The canary's spawn request and the reply marker it asks for."""
    marker = "PENTACLE_UPGRADE_CANARY_" + token
    return ({"objective": "Provider CLI upgrade canary", "host": host,
             "session_name": ("upgrade-canary-" + provider + "-" + token)[:60],
             "provider": provider, "visibility": "hidden", "schema": "SpawnRequestV2",
             "spawn_profile": "desktop_manual", "model": model, "effort": effort,
             "resolution_source": "explicit_override", "idempotency_key": token * 2,
             "account": account, "initial_prompt": f"Reply exactly {marker} and do nothing else."}, marker)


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


# --- The operation ----------------------------------------------------------

import asyncio  # noqa: E402
import hashlib  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import secrets  # noqa: E402
import time  # noqa: E402

log = logging.getLogger("chat_streamd_v2.provider_cli_upgrade")
HOLD_TTL = 900
INFLIGHT_WAIT = 60
RETRY_EVERY = 30
RETRY_WINDOW = 600
CANARY_TIMEOUT = 180
START_ATTEMPTS = 3
ASSISTANT_KINDS = frozenset({"ASSIST", "ASSIST_TEXT"})
OPEN_CELL = frozenset({"pending", "waiting_for_drain", "rolling"})
RETRY = frozenset({"spawn_frozen", "account_upgrade_hold_required", "account_repin_state_changed", "provider_cli_pin_stale",
                   "provider_timeout", "account_repin_home_busy", "upgrade_hold_lost", "upgrade_launch_in_flight",
                   "upgrade_host_held", "upgrade_home_busy", "account_host_unreachable", "upgrade_canary_hold_lost",
                   "upgrade_record_changed"})
HARD = frozenset({"provider_identity_changed", "account_repin_identity_invalid", "provider_cli_pin_mismatch",
                  "account_repin_execution_failed", "account_repin_observation_invalid", "account_repin_receipt_invalid",
                  "upgrade_canary_failed", "upgrade_canary_timeout", "release_tree_changed", "release_version_mismatch"})


# A repin outcome the daemon cannot know: kept as a candidate generation with its intent for reconciliation.
UNCERTAIN_REPIN = frozenset({"provider_timeout", "account_host_unreachable"})
# An owned repin attempt whose effect durable evidence cannot yet settle: the operation parks and keeps it.
UNRESOLVED = "upgrade_repin_unresolved"
# An owned attempt record whose row state, scope or arguments disagree: never interpreted or replayed.
CONFLICT = "upgrade_repin_record_conflict"
# A forward step found the operation no longer rolling (an operator cancel won): no new forward effect starts;
# the cell's journal is left for rollback.
SUPERSEDED = "upgrade_superseded"
# A transport ambiguity: if settlement proves the attempt committed, the commit is adopted as success.
# Every other failure keeps its class policy after settlement (a hard failure still reverts).
TRANSPORT = UNCERTAIN_REPIN | frozenset({"account_host_response_invalid"})


def attempt_status(a, host, provider, account, operation_id, generation=None, intent=None):
    """One durable decision about one exact repin attempt, from its own record: absent (never reserved,
    so never dispatched), committed (central commit done), settled (a valid zero or reconciled
    disposition), open (its effect is not yet settled) or conflict (the record disagrees with its own
    row state, its key, the burned generation or the operation's saved intent, so it is never trusted)."""
    from account_repin_state import resolved
    key = "repin:" + ":".join((host, provider, account, operation_id))
    row = a.conn.execute("SELECT state,data FROM v2_account_recovery WHERE binding_key=?", (key,)).fetchone()
    if not row:
        return "absent", None
    try:
        data = json.loads(row["data"])
    except (TypeError, ValueError):
        return "conflict", None
    arguments = data.get("arguments") if isinstance(data, dict) else None
    scope = {"host": host, "provider": provider, "account": account, "operation_id": operation_id}
    saved = {k: v for k, v in (intent or {}).items() if k != "_auth_context"}
    if (not isinstance(arguments, dict) or row["state"] != data.get("status")
            or any(arguments.get(k) != v for k, v in scope.items())
            or (generation is not None and arguments.get("new_generation") != generation)
            or (saved.get("operation_id") == operation_id and saved != arguments)):
        return "conflict", data if isinstance(data, dict) else None
    if data.get("status") == "done":
        return "committed", data
    try:
        return ("settled" if resolved(a, key) else "open"), data
    except AccountError:
        return "open", data


def owned_open(a, value):
    """Every unresolved attempt the operation owns, open or conflicting, as (cell, attempt, status):
    exactly <operation_id>-<burned generation> on its own cells."""
    out = []
    for key, cell in (value.get("cells") or {}).items():
        for generation in cell.get("used_generations") or []:
            attempt = value["operation_id"] + "-" + generation
            status = attempt_status(a, cell["host"], value["provider"], cell["account"], attempt, generation,
                                    cell.get("repin_intent"))[0]
            if status in ("open", "conflict"):
                out.append((key, attempt, status))
    return out


def outstanding(cell):
    """Durable work a rollback must undo or clean up on a cell, whatever its planning state."""
    return bool(cell["state"] == "rolled" or cell.get("candidate_generations") or cell.get("repin_intent")
                or cell.get("release_select") or cell.get("intent") in ("services_down", "selected")
                or cell.get("services_down"))


def committed_off_active(accounts, value):
    """Cells whose live binding is one of this operation's candidate generations, whatever their state."""
    out = []
    for key, cell in value["cells"].items():
        if cell.get("candidate_generations"):
            binding = accounts._available(accounts._cell(cell["host"], value["provider"], cell["account"]))
            if binding.generation in cell["candidate_generations"]:
                out.append(key)
    return out


def touched(cell):
    """A cell a roll has started on: it is mid-roll or holds durable work."""
    return cell["state"] == "rolling" or outstanding(cell)


def unresolved_step(found):
    key, attempt, status = found[0]
    return Step(CONFLICT if status == "conflict" else UNRESOLVED, cell=key, attempt=attempt)


def _now():
    return time.time()


def classify(code):
    return "retry" if code in RETRY else "hard" if code in HARD else "park"


from provider_accounts import AccountError  # noqa: E402


class Step(AccountError):
    """A classified cell outcome; `code` is a typed refusal name."""

    def __init__(self, code, **detail):
        super().__init__(code, **detail)
        self.code, self.detail = code, detail


def _code(exc):
    return exc.code if isinstance(exc, Step) else str(exc) or type(exc).__name__


class Effects:
    """Daemon and host effects. Tests replace this with an in-memory fleet."""

    def __init__(self, runtime):
        self.runtime = runtime

    @property
    def executor(self):
        if self.runtime.executor is None:
            raise Step("provider_cli_verification_unavailable")
        return self.runtime.executor

    def hosts(self):
        local = getattr(self.runtime.sessions, "local_host", None)
        hosts = getattr(self.executor, "hosts", None)
        return {host: host == local or bool(hosts and hosts.is_online(host))
                for host in sorted(self.runtime.policy.get("executors", {}))}

    def platform(self, host):
        return self.runtime.policy.get("executors", {}).get(host, {}).get("platform")

    async def stage(self, host, provider, version, platform, op):
        return await self.executor.release(host, provider, "release-stage", op, version=version, platform=platform)

    async def select(self, host, provider, alias, op, release=None, restore=False):
        return await self.executor.release(host, provider, "release-select", op, alias=alias, release=release,
                                           restore=restore)

    async def services(self, host, provider, op, *, stop):
        if stop:
            launchers = await self.executor.launcher_descriptors(host, provider)
            return await self.executor.release(host, provider, "services-stop", op,
                                               reconcile={"managed_launchers": launchers})
        return await self.executor.release(host, provider, "services-start", op)

    async def repin(self, message, authority):
        from account_repin_state import repin
        return await repin(self.executor, message, message.get("_auth_context") or {}, authority=authority)

    async def seats(self, host, provider, alias):
        rows = await self.runtime.store.list_sessions()
        return sorted(r["stream_id"] for r in rows if r.get("status") == "open"
                      and (r.get("account_binding") or {}).get("host") == host
                      and (r.get("account_binding") or {}).get("provider") == provider
                      and (r.get("account_binding") or {}).get("alias") == alias)

    async def in_flight(self, host, provider):
        count = 0
        for row in await self.runtime.store.reservations():
            if row.get("host") != host:
                continue
            try:
                payload = row.get("payload") or {}
                payload = json.loads(payload) if isinstance(payload, str) else payload
                seen = payload.get("provider") or (payload.get("open_fields") or {}).get("provider")
            except (TypeError, ValueError, AttributeError):
                seen = None
            if not seen or seen == provider:  # an unreadable provider counts as matching
                count += 1
        return count

    async def unmanaged(self, host, provider, alias):
        try:
            binding = await self.runtime.run(lambda a: a._available(a._cell(host, provider, alias)))
            launchers = await self.executor.launcher_descriptors(host, provider)
            value = await self.executor.execute(binding, "launcher-status", "upgrade-unmanaged:" + binding.key,
                                                reconcile={"managed_launchers": launchers, "name_unmanaged": True})
            return [r for r in value.get("unmanaged", []) if isinstance(r, dict)]
        except Exception:  # noqa: BLE001 - diagnostic only
            return []

    async def canary(self, record, request, on_seat=None):
        """Spawn the sealed canary, record its exact seat generation through `on_seat` before waiting,
        and close only that seat generation."""
        host, name = request["host"], request["session_name"]
        marker = request["_marker"]
        message = {k: v for k, v in request.items() if k != "_marker"}
        # Exactly the sealed wire fields: any added wire field (even "type") fails the seal at every check.
        from _shared.spawn_profiles import CATALOG_VERSION
        message.update({"catalog_version": CATALOG_VERSION, CANARY_MARKER: record["operation_id"],
                        "_auth_context": canary_auth()})
        reply = await self.runtime.spawnctl.spawn(message, host)
        stream = reply["stream_id"]
        spawned = await self.runtime.store.fetch_session(host, name)
        seat = (spawned or {}).get("session_generation")
        try:
            if not seat:
                raise Step("upgrade_canary_failed", reason="seat_unknown")
            if on_seat is not None:
                await on_seat(seat)
            deadline = time.monotonic() + CANARY_TIMEOUT
            while time.monotonic() < deadline:
                events = await self.runtime.store.fetch_session_event_tail(stream, limit=200)
                if any(e.get("kind") in ASSISTANT_KINDS and marker in str(e.get("text") or "") for e in events):
                    break
                await asyncio.sleep(2)
            else:
                raise Step("upgrade_canary_timeout")
            row = await self.runtime.store.fetch_session(host, name)
            if not row or row.get("session_generation") != seat:
                raise Step("upgrade_canary_failed", reason="seat_replaced")
            admitted = await self.runtime.run(lambda a: a.conn.execute(
                "SELECT v FROM kv WHERE k=?", ("provider_cli.admission:" + stream + ":" + str(seat),)
            ).fetchone())
            return {"stream_id": stream, "binding": row.get("account_binding"),
                    "admission": json.loads(admitted[0]) if admitted else None}
        finally:
            if seat:
                await self.close_seat(host, name, seat)

    async def close_seat(self, host, name, seat):
        """Close exactly seat generation `seat` of `host:name`; a seat that replaced it stays open."""
        try:
            await self.runtime.sessions.close(host, name, "provider upgrade canary", close_kind="session_close",
                                              expected_generation=seat)
        except Exception:  # noqa: BLE001 - a fenced or failed close is read back below
            log.warning("subsystem=provider_cli_upgrade action=canary_close_failed stream=%s:%s", host, name)
        row = await self.runtime.store.fetch_session(host, name)
        return bool(row and row.get("session_generation") == seat and row.get("status") == "closed")

    async def close_canary(self, provider, canary):
        """Close the operation's own canary seat after a restart: only the exact seat generation the
        canary recorded, still bound to the canary's login. Any other seat under that name is left alone."""
        seat = canary.get("seat_generation")
        if not seat:
            return False
        row = await self.runtime.store.fetch_session(canary["host"], canary["session_name"])
        if (not row or row.get("status") == "closed" or row.get("session_generation") != seat
                or row.get("provider") != provider
                or (row.get("account_binding") or {}).get("generation") != canary["generation"]):
            return False
        return await self.close_seat(canary["host"], canary["session_name"], seat)

    async def notify(self, stream_id, text, *, key):
        """One durable outbound notice per transition `key` to the commissioning seat. The queue owns
        delivery and retries; a failure to enqueue is logged and never reaches the operation record."""
        log.info("subsystem=provider_cli_upgrade action=notice stream=%s text=%s", stream_id, text)
        if not stream_id:
            return
        from outbound_notices import ensure_notice_marker
        notice_id = "provider-upgrade:" + hashlib.sha256(key.encode()).hexdigest()[:32]
        try:
            await self.runtime.store.enqueue_outbound_notice(
                notice_id=notice_id, tell_id=notice_id, kind="provider_upgrade", dedupe_key=notice_id,
                recipient_stream_id=stream_id, body=ensure_notice_marker(notice_id, text))
        except Exception:  # noqa: BLE001 - a lost notice never changes upgrade state
            log.exception("subsystem=provider_cli_upgrade action=notice_failed stream=%s", stream_id)


class Upgrades:
    """One driver task per open operation, restarted from its record at daemon start."""

    def __init__(self, runtime, effects=None, *, sleep=asyncio.sleep, clock=_now):
        self.runtime = runtime
        self.effects = effects or Effects(runtime)
        self.sleep, self.clock = sleep, clock
        self.tasks = {}
        self.stopping = False
        self.locks = {p: asyncio.Lock() for p in PROVIDERS}
        self.wakes = set()
        self.rollback_retry = {}

    # -- records ------------------------------------------------------------

    async def load(self, provider):
        return await self.runtime.run(lambda a: record(a.conn, provider))

    async def write(self, value, event=None):
        """Persist `value` only over the record revision it was read at; a stale writer is refused."""
        from account_store import transaction
        base = value.get("record_revision", 0)
        value = {**value, "updated_at": self.clock(), "record_revision": base + 1}
        if event:
            history = list(value.get("history") or [])[-49:]
            history.append({"at": self.clock(), **event})
            value["history"] = history

        def commit(a):
            with transaction(a.conn):
                stored = record(a.conn, value["provider"])
                if stored is not None and stored.get("operation_id") == value["operation_id"]:
                    if stored.get("record_revision", 0) != base:
                        raise Step("upgrade_record_changed", state=stored.get("state"))
                elif stored is not None and (is_open(stored) or base):
                    # Only a new operation's first write may replace another operation's record, and never an open one.
                    raise Step("upgrade_record_changed", state=stored.get("state"), other_operation_id=stored.get("operation_id"))
                if value["state"] in TERMINAL:
                    unresolved = owned_open(a, value)
                    if unresolved:
                        raise unresolved_step(unresolved)
                save(a.conn, value)
                if value["state"] in TERMINAL:
                    from provider_cli_pin import canonical as dump
                    a.conn.execute("INSERT OR REPLACE INTO v2_account_recovery VALUES (?,?,?)",
                                   (RECEIPT + value["operation_id"], "done", dump(value)))
        await self.runtime.run(commit, settle_on_cancel=True)
        if event:
            log.info("subsystem=provider_cli_upgrade operation=%s provider=%s state=%s event=%s",
                     value["operation_id"], value["provider"], value["state"], json.dumps(event, sort_keys=True))
        return value

    async def transition(self, value, state, **changes):
        value = await self.write({**value, **changes, "state": state}, {"state": state,
                                 **{k: v for k, v in changes.items() if k in {"park_reason", "next_action", "reason"}}})
        self.rollback_retry.pop(value["provider"], None)  # a phase change, park or terminal restarts the clock
        if state in TERMINAL or state == "parked" or changes.get("notify"):
            commissioner = (value.get("commissioner") or {}).get("stream_id")
            text = f"provider upgrade {value['provider']} {value['version']}: {state}"
            if value.get("next_action"):
                text += f"; next: {value['next_action']}"
            key = f"{value['operation_id']}:{state}:{value['updated_at']}"
            try:
                await self.effects.notify(commissioner, text, key=key)
            except Exception:  # noqa: BLE001 - the transition is already durable
                log.exception("subsystem=provider_cli_upgrade action=notice_failed operation=%s", value["operation_id"])
        return value

    # -- authority ------------------------------------------------------------

    async def authorize(self, auth):
        from provider_cli_pin import privileged
        if privileged(auth):
            return {"operator": True, "stream_id": auth.get("stream_id"), "session_generation": None}
        row = await self.runtime._front_desk(auth)
        return {"operator": False, "stream_id": row["stream_id"], "session_generation": row.get("session_generation")}

    def repin_authority(self, provider, operation_id):
        async def authority(_auth):
            value = await self.load(provider)
            if not is_open(value) or value.get("operation_id") != operation_id:
                raise Step("account_control_unauthorized")
        return authority

    # -- cells ----------------------------------------------------------------

    async def cells(self, provider):
        """Every registered cell of a provider with its eligibility."""
        readback = await self.runtime.run(lambda a: a.readback(now=self.runtime.clock()))
        from account_repin_state import causes
        online = self.effects.hosts()
        result = {}
        for row in readback["accounts"]:
            if row["provider"] != provider or not row.get("active"):
                continue
            reason = None
            if not row.get("enabled"):
                reason = "disabled"
            elif not self.runtime.manages(row["host"], provider):
                reason = "account_policy_off"
            elif not online.get(row["host"]):
                reason = "offline"
            elif row.get("health") != "healthy":
                reason = "unhealthy"
            else:
                cell = {"host": row["host"], "provider": provider, "account": row["alias"]}
                if await self.runtime.run(lambda a, c=cell: bool(causes(a, c))):
                    reason = "unresolved_repin"
                else:
                    try:
                        from provider_cli_pin import consumer_current
                        await self.runtime.run(lambda a, h=row["host"]: consumer_current(
                            a, h, getattr(self.runtime.sessions, "local_host", None), self.runtime.clock()))
                    except Exception:  # noqa: BLE001
                        reason = "satellite_not_current"
            result[cell_key(row["host"], row["alias"])] = {
                "host": row["host"], "account": row["alias"], "generation": row["generation"],
                "version": row.get("version"), "executable_sha256": row.get("executable_sha256"),
                "state": "skipped" if reason else "pending", **({"reason": reason} if reason else {})}
        return result

    async def order(self, provider, cells):
        """No open seat first, then the non-default account, then host and account."""
        defaults = await self.runtime.run(lambda a: {r["host"]: r["alias"] for r in a.conn.execute(
            "SELECT host,alias FROM v2_account_defaults WHERE provider=?", (provider,))})
        keyed = []
        for key, cell in cells.items():
            if cell["state"] == "skipped":
                continue
            seats = await self.effects.seats(cell["host"], provider, cell["account"])
            keyed.append(((bool(seats), defaults.get(cell["host"]) == cell["account"], cell["host"], cell["account"]), key))
        return [key for _, key in sorted(keyed)]

    # -- public actions --------------------------------------------------------

    async def start(self, message, auth):
        provider, version = message.get("provider"), message.get("version")
        from _shared.provider_cli_release import SEMVER
        if provider not in PROVIDERS or not isinstance(version, str) or not SEMVER.fullmatch(version):
            raise Step("provider_upgrade_request_invalid")
        commissioner = await self.authorize(auth)
        target = message.get("canary_cell")
        if "canary_cell" in message and (message.get("canary_only") is not True or not isinstance(target, str) or not target):
            raise Step("provider_upgrade_request_invalid")
        async with self.locks[provider]:
            existing = await self.load(provider)
            if is_open(existing):
                if (existing["version"] != version
                        or existing["mode"]["canary_only"] != bool(message.get("canary_only"))
                        or existing["mode"].get("canary_cell") != target):
                    raise Step("provider_upgrade_open", operation_id=existing["operation_id"])
                if existing["state"] == "parked":
                    # Resume from the recorded state with the same command.
                    resumed = existing.get("parked_from") or "rolling"
                    existing = await self.transition(existing, resumed, park_reason=None, next_action=None)
                self.launch(provider)
                return existing
            from provider_cli_pin import current
            active = await self.runtime.run(current)
            catch_up = active["providers"][provider]["version"] == version
            cells = await self.cells(provider)
            if catch_up:
                # Catch-up rolls only eligible cells that are off the active entry.
                cells = {k: c for k, c in cells.items()
                         if c["state"] == "skipped" or not on_entry(provider, c, active["providers"][provider])}
            if target is not None:
                # Bind the rehearsal before drain checks so waiting can never roll another cell.
                if target not in cells or cells[target]["state"] != "pending":
                    raise Step("provider_upgrade_request_invalid")
                cells = {target: cells[target]}
            busy = {k: await self.effects.seats(c["host"], provider, c["account"])
                    for k, c in cells.items() if c["state"] == "pending"}
            busy = {k: v for k, v in busy.items() if v}
            if busy and not message.get("allow_waiting"):
                return {"state": "drain_required", "provider": provider, "version": version,
                        "seats": busy, "next_action": "drain these seats or rerun with --allow-waiting"}
            await self.preflight_pools(provider, cells)
            if catch_up:
                if not any(c["state"] == "pending" for c in cells.values()):
                    return {"state": "done", "provider": provider, "version": version, "catch_up": True,
                            "cells": cells, "next_action": None}
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.clock()))
            value = {"operation_id": f"pcu-{provider}-{version.replace('.', '')}-{stamp}-{secrets.token_hex(3)}",
                     "provider": provider, "version": version, "state": "staging", "created_at": self.clock(),
                     "mode": {"allow_waiting": bool(message.get("allow_waiting")),
                              "canary_only": bool(message.get("canary_only")),
                              "canary_model": message.get("canary_model"), "catch_up": catch_up},
                     "commissioner": commissioner, "base": active["providers"][provider],
                     "candidate": None, "cells": cells, "order": [], "holds": {}, "staging": {}}
            if target is not None:
                value["mode"]["canary_cell"] = target
            value = await self.write(value, {"state": "staging", "commissioner": commissioner.get("stream_id")})
            self.launch(provider)
            return value

    async def preflight_pools(self, provider, cells):
        """The canary needs ordinary admission, pool controls included; no override is granted."""
        for key, cell in cells.items():
            if cell["state"] != "pending":
                continue
            try:
                binding = await self.runtime.run(lambda a, c=cell: a._available(a._cell(c["host"], provider, c["account"])))
                decision = await self.runtime.run(lambda a, b=binding: self.runtime._pool_decision(a, b, {}, None))
            except AccountError as exc:
                raise Step(str(exc), host=cell["host"], account=cell["account"],
                           **{k: v for k, v in exc.context.items() if k == "pool_id"}) from None
            eligibility = decision[0] if isinstance(decision, tuple) else decision
            if isinstance(eligibility, dict) and eligibility.get("eligible") is False:
                raise Step(eligibility.get("code") or "account_pool_blocked", host=cell["host"], account=cell["account"],
                           pool_id=eligibility.get("pool_id"))

    async def cancel(self, provider, auth):
        if provider not in PROVIDERS:
            raise Step("provider_upgrade_request_invalid")
        await self.authorize(auth)
        async with self.locks[provider]:
            value = await self.load(provider)
            if not is_open(value):
                raise Step("provider_upgrade_not_open")
            # A promotion whose pin receipt committed is finished, never rolled back.
            prior = await self.promotion_receipt(value)
            if prior is not None:
                return await self.transition(value, "done", pin_revision=prior["pin"]["revision"], next_action=None)
            operation_id = value["operation_id"]
            try:
                for _ in range(5):
                    if value["state"] in {"rolling_back"}:
                        return value  # a repeat cancel; the wake below recovers a stalled rollback
                    try:
                        return await self.transition(value, "rolling_back", reason="cancel", cancel_requested=True)
                    except Step as exc:
                        # The driver won the write: retry this command against the same operation only.
                        if exc.code != "upgrade_record_changed":
                            raise
                        value = await self.load(provider)
                        if not is_open(value) or value["operation_id"] != operation_id:
                            raise Step("provider_upgrade_not_open") from None
                        prior = await self.promotion_receipt(value)
                        if prior is not None:
                            return await self.transition(value, "done", pin_revision=prior["pin"]["revision"], next_action=None)
                raise Step("upgrade_record_changed")
            finally:
                self.launch(provider)  # also when this request is cancelled after its write committed

    async def abandon(self, provider, ack, auth):
        if provider not in PROVIDERS:
            raise Step("provider_upgrade_request_invalid")
        await self.authorize(auth)
        if not isinstance(ack, str) or not ack.strip():
            raise Step("provider_upgrade_ack_required")
        async with self.locks[provider]:
            value = await self.load(provider)
            if not is_open(value):
                raise Step("provider_upgrade_not_open")
            if value["state"] != "parked":
                raise Step("provider_upgrade_not_parked", state=value["state"])
            prior = await self.promotion_receipt(value)
            if prior is not None:
                # The pin names this operation's promotion: it is finished, never abandoned.
                return await self.transition(value, "done", pin_revision=prior["pin"]["revision"], next_action=None)
            unresolved = await self.runtime.run(lambda a: owned_open(a, value))
            if unresolved:
                raise unresolved_step(unresolved)
            off = await self.runtime.run(lambda a: committed_off_active(a, value))
            return await self.transition(value, "abandoned", reason=ack.strip()[:200], left_off_active_pin=off,
                                         next_action="run provider upgrade with the active version to catch up" if off else None)

    async def status(self):
        result = []
        for provider in PROVIDERS:
            value = await self.load(provider)
            if value is not None:
                result.append(public(value))
        return result

    # -- the driver ------------------------------------------------------------

    def launch(self, provider):
        """Make sure one driver will look at the current record: start one, or wake the running one."""
        if self.stopping:
            return
        task = self.tasks.get(provider)
        if task is not None and not task.done():
            self.wakes.add(provider)
            return
        self.tasks[provider] = asyncio.create_task(self.worker(provider))

    async def worker(self, provider):
        while True:
            self.wakes.discard(provider)
            await self.drive(provider)
            # Checked and retired with no await in between, so a wake during the pass is never lost.
            if self.stopping or provider not in self.wakes:
                return

    async def resume(self):
        for provider in PROVIDERS:
            value = await self.load(provider)
            if is_open(value) and value["state"] != "parked":
                self.launch(provider)

    async def stop(self, grace=30):
        """No new cell roll starts; a roll in progress gets a bounded finish, then restart recovery owns it."""
        self.stopping = True
        tasks = [t for t in self.tasks.values() if not t.done()]
        if tasks:
            _, unfinished = await asyncio.wait(tasks, timeout=grace)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def drive(self, provider):
        try:
            pass_identity = None
            await self.service_debt(provider)
            retry_since, changed = None, 0
            while not self.stopping:
                value = await self.load(provider)
                if not is_open(value) or value["state"] == "parked":
                    return
                pass_identity = (value["operation_id"], value["state"])
                try:
                    if value["state"] == "staging":
                        await self.staging(value)
                    elif value["state"] == "rolling":
                        if not await self.rolling(value):
                            return
                    elif value["state"] == "rolling_back":
                        if not await self.rolling_back(value):
                            return
                    elif value["state"] == "promoting":
                        await self.promote(value)
                    retry_since, changed = None, 0
                except Step as exc:
                    # A retry-class step, such as a stale write refused after an operator cancel, re-reads the
                    # record and continues from its current state, within RETRY_WINDOW; then it parks below.
                    if classify(exc.code) != "retry":
                        raise
                    log.info("subsystem=provider_cli_upgrade action=driver_retry provider=%s code=%s", provider, exc.code)
                    if exc.code == "upgrade_record_changed":
                        changed += 1
                        if changed > 50:
                            raise
                        continue
                    retry_since = self.clock() if retry_since is None else retry_since
                    if self.clock() - retry_since >= RETRY_WINDOW:
                        raise
                    await self.sleep(RETRY_EVERY)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - an operation never dies silently
            log.exception("subsystem=provider_cli_upgrade action=driver_failed provider=%s", provider)
            value = await self.load(provider)
            if not is_open(value) or value["state"] == "parked":
                return
            if pass_identity is not None and (value["operation_id"], value["state"]) != pass_identity:
                self.wakes.add(provider)  # the failure belongs to a phase that is over: redispatch, never park
                return
            try:
                await self.park(value, _code(exc), **(exc.detail if isinstance(exc, Step) else {}))
            except Step as again:
                if again.code != "upgrade_record_changed":
                    raise
                self.wakes.add(provider)

    async def service_debt(self, provider):
        """Restart services a crash left stopped outside a rolling cell's own recovery, before any other work."""
        value = await self.load(provider)
        if not is_open(value):
            return
        for key, cell in value["cells"].items():
            if cell.get("services_down") and cell["state"] != "rolling":
                await self.start_services(value, cell["host"])
                value = await self.set_cell(await self.load(provider), key, services_down=None)

    async def park(self, value, reason, *, next_action=None, **detail):
        keep = reason != "provider_entry_changed"
        return await self.transition(value, "parked", park_reason=reason, parked_from=value["state"],
            park_detail=detail, candidate_kept=keep,
            next_action=next_action or ("provider cancel to roll the cells to the new active entry"
                                        if reason == "provider_entry_changed" else
                                        f"settle repin attempt {detail.get('attempt')} through account recovery, then rerun "
                                        "provider upgrade to resume; cancel rolls back once it settles; abandon is refused "
                                        "while it is open" if reason == UNRESOLVED else
                                        f"repin record {detail.get('attempt')} disagrees with its row state, scope or the saved "
                                        "intent; repair it through account recovery, then rerun provider upgrade; cancel and "
                                        "abandon are refused while it is unresolved" if reason == CONFLICT else
                                        "fix the named cause, then rerun provider upgrade, or provider cancel, or provider abandon"))

    async def entry_unchanged(self, value):
        from provider_cli_pin import current
        active = await self.runtime.run(current)
        return active["providers"][value["provider"]] == value["base"] or value["mode"].get("catch_up")

    async def staging(self, value):
        from provider_cli_pin import current
        active = await self.runtime.run(current)
        platforms = sorted(active["providers"][value["provider"]]["artifacts"])
        online = [h for h, up in self.effects.hosts().items() if up]
        receipts = dict(value.get("staging") or {})
        try:
            for host in online:
                for platform in platforms:
                    if receipts.get(host, {}).get(platform):
                        continue
                    receipt = await self.effects.stage(host, value["provider"], value["version"], platform,
                                                       value["operation_id"] + "-stage")
                    receipts.setdefault(host, {})[platform] = receipt
                    value = await self.write({**value, "staging": receipts})
        except Exception as exc:  # noqa: BLE001
            await self.transition(value, "failed_before_mutation", reason=_code(exc),
                                  next_action="fix the staging cause and rerun the same command")
            return
        candidate = {}
        for platform in platforms:
            artifacts = {canonical_artifact(receipts[h][platform]["artifact"]) for h in online}
            if len(artifacts) != 1:
                await self.transition(value, "failed_before_mutation", reason="release_hash_disagreement",
                                      platform=platform, next_action="hosts staged different packages; investigate")
                return
            candidate[platform] = json.loads(artifacts.pop())
        entry = {"version": value["version"], "artifacts": candidate}
        if value["mode"].get("catch_up"):
            if entry != active["providers"][value["provider"]]:
                await self.transition(value, "failed_before_mutation", reason="release_hash_disagreement",
                                      next_action="the staged package differs from the active pin")
                return
        await self.transition(value, "rolling", candidate=None if value["mode"].get("catch_up") else entry,
                              target_entry=entry, order=await self.order(value["provider"], value["cells"]))

    async def rolling(self, value):
        if not await self.entry_unchanged(value):
            await self.park(value, "provider_entry_changed")
            return False
        if value["mode"].get("canary_only"):
            # A rehearsal stops after its first rolled cell, also when a restart cut the stop write.
            if any(c["state"] == "rolled" for c in value["cells"].values()):
                if not value.get("rehearsal_complete"):
                    await self.write({**value, "rehearsal_complete": True, "next_action": "provider cancel"},
                                     {"rehearsal_complete": True})
                return False
        pending = [k for k in value["order"] if value["cells"][k]["state"] in {"pending", "waiting_for_drain", "rolling"}]
        if value["mode"].get("canary_only"):
            pending = [k for k in pending if touched(value["cells"][k])][:1] or pending
        if not pending:
            if value["mode"].get("canary_only"):
                await self.transition(value, "failed_before_mutation", reason="rehearsal_no_eligible_cell",
                                      next_action="no cell can be rehearsed; check eligibility, then rerun")
                return False
            if value["mode"].get("catch_up"):
                await self.transition(value, "done", next_action=None)
            else:
                await self.transition(value, "promoting")
            return True
        progressed = False
        for key in pending:
            value = await self.load(value["provider"])
            if value["state"] != "rolling":
                return True
            cell = value["cells"][key]
            seats = await self.effects.seats(cell["host"], value["provider"], cell["account"])
            if seats and cell["state"] != "rolling":
                value = await self.set_cell(value, key, state="waiting_for_drain", seats=seats)
                continue
            outcome = await self.roll(value, key)
            progressed = True
            value = await self.load(value["provider"])
            if value["state"] != "rolling":
                return True  # cancelled or parked meanwhile: the driver continues from the current state
            if outcome == "rolled" and value["mode"].get("canary_only"):
                await self.write({**value, "rehearsal_complete": True, "next_action": "provider cancel"},
                                 {"rehearsal_complete": key})
                return False
            if value["mode"].get("canary_only") and touched(value["cells"][key]):
                break  # a rehearsal works on the one cell it touched until that cell finishes
            if value["state"] != "rolling":
                return True
        if not progressed:
            await self.sleep(RETRY_EVERY)
        return True

    async def patch(self, value, mutate, event=None):
        """Write a driver-owned field (a cell, hold or canary). A concurrent operator write such as cancel is
        kept: on a stale-record refusal the change is re-applied to the current record of the same open
        operation. Operation state changes never use this; they stay compare-and-swap."""
        for _ in range(5):
            try:
                return await self.write(mutate(value), event)
            except Step as exc:
                if exc.code != "upgrade_record_changed":
                    raise
                current = await self.load(value["provider"])
                if not is_open(current) or current["operation_id"] != value["operation_id"]:
                    raise
                value = current
        raise Step("upgrade_record_changed")

    async def set_cell(self, value, key, *, forward=False, **changes):
        def mutate(v):
            if forward and v["state"] != "rolling":
                raise Step(SUPERSEDED)  # the forward journal write is the fence: nothing goes out after a cancel
            cells = dict(v["cells"])
            cells[key] = {**cells[key], **changes}
            return {**v, "cells": cells}
        return await self.patch(value, mutate, {"cell": key, **{k: v for k, v in changes.items()
                                                                if k in {"state", "reason", "seats"}}})

    async def recover(self, value, key):
        """A roll interrupted by a restart, or a revert deferred for lack of an owned hold. Services are
        restarted first (cleanup never waits); every cell mutation then runs under this operation's own
        current hold with the home drained, or the step retries."""
        provider = value["provider"]
        cell = value["cells"][key]
        host = cell["host"]
        if cell.get("intent") in ("services_down", "selected"):
            await self.start_services(value, host)
        hold = await self.take_hold(await self.load(provider), host)
        try:
            canary = (await self.load(provider)).get("canary")
            if canary and canary.get("cell") == key:
                await self.effects.close_canary(provider, canary)
                await self.patch(await self.load(provider), lambda v: {**v, "canary": None})
            await self.ready_to_mutate(host, provider, cell["account"], hold)
            # Every owned attempt settles from durable evidence first; an unsettled one parks.
            await self.settle_cell(provider, key)
            value = await self.load(provider)
            cell = value["cells"][key]
            binding = await self.runtime.run(lambda a: a._available(a._cell(host, provider, cell["account"])))
            if (cell.get("intent") == "selected" or cell.get("release_select")
                    or binding.generation in (cell.get("candidate_generations") or [])):
                await self.revert(value, key, hold)
        finally:
            await self.drop_hold(await self.load(provider), host)
        value = await self.set_cell(await self.load(provider), key, state="pending", intent=None)
        failure = value["cells"][key].get("pending_failure")
        if failure and failure.get("direction") == "forward" and classify(failure["code"]) == "hard":
            # A hard failure interrupted before it was classified keeps its policy: roll everything back.
            value = await self.set_cell(value, key, pending_failure=None, last_outcome={"code": failure["code"]})
            if value["state"] == "rolling":
                await self.transition(value, "rolling_back", reason=failure["code"], failed_cell=key)

    async def roll(self, value, key):
        """Roll one cell with retries; returns the cell's final state."""
        started = self.clock()
        timeouts = 0
        while True:
            value = await self.load(value["provider"])
            if value["state"] != "rolling":
                return "stopped"  # cancelled or parked meanwhile: rollback or the operator owns the cell now
            if value["cells"][key]["state"] == "rolling":
                # An interrupted roll, or a revert deferred for lack of an owned hold, settles first.
                try:
                    await self.recover(value, key)
                    if (await self.load(value["provider"]))["state"] != "rolling":
                        return "reverted"
                except Step as exc:
                    if exc.code not in (UNRESOLVED, CONFLICT) and classify(exc.code) not in ("park", "retry"):
                        raise
                    value = await self.set_cell(await self.load(value["provider"]), key, last_outcome={"code": exc.code})
                    if value["state"] != "rolling":
                        return "stopped"  # a cancel won meanwhile: rollback decides, not this failure
                    if exc.code in (UNRESOLVED, CONFLICT) or classify(exc.code) == "park":
                        await self.park(value, exc.code, **{"cell": key, **exc.detail})
                        return "parked"
                    if self.clock() - started >= RETRY_WINDOW and not exc.detail.get("other_operation"):
                        await self.park(value, exc.code, cell=key)
                        return "parked"
                    await self.sleep(RETRY_EVERY)
                continue
            try:
                await self.roll_once(value, key)
                return "rolled"
            except Step as exc:
                if exc.code == SUPERSEDED:
                    return "stopped"
                value = await self.load(value["provider"])
                kind = classify(exc.code)
                if exc.code == "provider_timeout":
                    timeouts += 1
                    kind = "retry" if timeouts <= 1 else "park"
                value = await self.set_cell(value, key, last_outcome={"code": exc.code, **exc.detail})
                if value["state"] != "rolling":
                    return "stopped"  # a cancel won meanwhile: this forward failure takes no policy decision
                if not await self.entry_unchanged(value):
                    # A manual pin-set governs at once; the operation parks instead of classifying the cell.
                    value = await self.set_cell(value, key, pending_failure=None)
                    if value["state"] != "rolling":
                        return "stopped"
                    await self.park(value, "provider_entry_changed", cell=key)
                    return "parked"
                if kind == "hard":
                    cells = {**value["cells"], key: {**value["cells"][key], "pending_failure": None}}
                    await self.transition({**value, "cells": cells}, "rolling_back", reason=exc.code, failed_cell=key)
                    return "reverted"
                if kind == "park":
                    value = await self.set_cell(value, key, pending_failure=None)
                    if value["state"] != "rolling":
                        return "stopped"
                    await self.park(value, exc.code, **{"cell": key, **exc.detail})
                    return "parked"
                if exc.detail.get("other_operation"):
                    started = self.clock()  # another provider's operation is waited on without limit
                elif self.clock() - started >= RETRY_WINDOW:
                    seats = await self.effects.seats(value["cells"][key]["host"], value["provider"],
                                                     value["cells"][key]["account"])
                    value = await self.load(value["provider"])
                    if value["state"] != "rolling":
                        return "stopped"
                    if seats:
                        cell = value["cells"][key]
                        if outstanding(cell) or cell["state"] == "rolling":
                            # A cell with a journal stays rolling, so recovery or rollback still sees its work.
                            await self.set_cell(value, key, seats=seats)
                        else:
                            await self.set_cell(value, key, state="waiting_for_drain", seats=seats)
                        return "waiting_for_drain"
                    detail = dict(exc.detail)
                    if exc.code == "account_repin_home_busy":
                        cell = value["cells"][key]
                        detail["unmanaged"] = await self.effects.unmanaged(cell["host"], value["provider"], cell["account"])
                    await self.park(value, exc.code, **{**detail, "cell": key})
                    return "parked"
                await self.sleep(RETRY_EVERY)

    async def take_hold(self, value, host):
        """Insert this operation's own scoped hold only when the host has none."""
        from account_store import transaction
        from store import hold_view
        now = self.clock()
        reason = "provider upgrade " + value["operation_id"]
        own = (value.get("holds") or {}).get(host)

        def insert(a):
            with transaction(a.conn):
                held = hold_view(a.conn.execute("SELECT * FROM v2_spawn_admission_hold WHERE host=?", (host,)).fetchone())
                if held is not None and float(held["held_until"]) > now and held != own:
                    return None, held
                if held is not None:
                    a.conn.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?", (host,))
                a.conn.execute("INSERT INTO v2_spawn_admission_hold(host,held_until,reason,set_at,provider) VALUES (?,?,?,?,?)",
                               (host, now + HOLD_TTL, reason, now, value["provider"]))
                return hold_view(a.conn.execute("SELECT * FROM v2_spawn_admission_hold WHERE host=?", (host,)).fetchone()), None
        row, other = await self.runtime.run(insert, settle_on_cancel=True)
        if row is None:
            owner = other.get("reason") or ""
            peer = next((p for p in PROVIDERS if p != value["provider"]), None)
            peer_op = await self.load(peer)
            waits = bool(is_open(peer_op) and owner == "provider upgrade " + peer_op["operation_id"])
            raise Step("upgrade_host_held", **({"other_operation": True} if waits else {}))
        await self.patch(value, lambda v: {**v, "holds": {**(v.get("holds") or {}), host: row}}, {"hold": host})
        return row

    async def hold_is(self, host, row):
        from store import hold_view
        current = await self.runtime.run(lambda a: hold_view(a.conn.execute(
            "SELECT * FROM v2_spawn_admission_hold WHERE host=?", (host,)).fetchone()))
        return current == row and float(row["held_until"]) > self.clock()

    async def ready_to_mutate(self, host, provider, account, hold):
        """A cell mutation needs this operation's own current hold and a freshly drained home."""
        if hold is None or not await self.hold_is(host, hold):
            raise Step("upgrade_hold_lost")
        if await self.effects.seats(host, provider, account):
            raise Step("upgrade_home_busy")
        if await self.effects.in_flight(host, provider):
            raise Step("upgrade_launch_in_flight")

    async def drop_hold(self, value, host):
        """Compare-delete only the exact row this operation wrote."""
        from account_store import transaction
        from store import hold_view
        row = (value.get("holds") or {}).get(host)
        if row is None:
            return

        def delete(a):
            with transaction(a.conn):
                current = hold_view(a.conn.execute("SELECT * FROM v2_spawn_admission_hold WHERE host=?", (host,)).fetchone())
                if current == row:
                    a.conn.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?", (host,))
        await self.runtime.run(delete, settle_on_cancel=True)
        await self.patch(await self.load(value["provider"]),
                         lambda v: {**v, "holds": {h: r for h, r in (v.get("holds") or {}).items() if h != host}},
                         {"hold_released": host})

    async def generation(self, value, cell):
        digits = value["version"].replace(".", "")
        date = time.strftime("%Y%m%d", time.gmtime(self.clock()))
        for attempt in range(1, 1000):
            candidate = f"{value['provider']}-{digits}-{date}-{cell['host']}-{cell['account']}-{attempt}"[:80]
            key = ":".join((cell["host"], value["provider"], cell["account"], candidate))
            used = await self.runtime.run(lambda a, k=key: a.bound(k) is not None)
            recorded = any(candidate in (c.get("used_generations") or []) for c in value["cells"].values())
            if not used and not recorded and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", candidate):
                return candidate
        raise Step("account_generation_exists")

    async def drained_launches(self, host, provider):
        deadline = self.clock() + INFLIGHT_WAIT
        while await self.effects.in_flight(host, provider):
            if self.clock() >= deadline:
                raise Step("upgrade_launch_in_flight")
            await self.sleep(1)

    async def repin_to(self, value, key, pin, reason, *, forward=False):
        """An ordinary repin of one cell to `pin`, under the operation's hold."""
        from provider_cli_pin import digest
        cell = value["cells"][key]
        binding = await self.runtime.run(lambda a: a._available(a._cell(cell["host"], value["provider"], cell["account"])))
        generation = await self.generation(value, cell)
        used = list(cell.get("used_generations") or []) + [generation]
        intent = {"host": cell["host"], "provider": value["provider"], "account": cell["account"],
                  "login_generation": binding.generation, "new_generation": generation,
                  "operation_id": value["operation_id"] + "-" + generation, "expected_pin_revision": pin["revision"],
                  "expected_pin_digest": digest(pin), "reason": reason}
        candidate = list(cell.get("candidate_generations") or [])
        if pin["providers"][value["provider"]] == value.get("candidate"):
            # Recorded before dispatch: a generation id is unused until this repin commits.
            candidate.append(generation)
        value = await self.set_cell(value, key, used_generations=used, candidate_generations=candidate,
                                    repin_intent=intent, forward=forward)
        failure = None
        try:
            await self.effects.repin({**intent, "_auth_context": {}},
                                     self.repin_authority(value["provider"], value["operation_id"]))
        except asyncio.CancelledError:
            raise  # the intent stays; restart recovery settles this exact attempt
        except Exception as exc:  # noqa: BLE001 - every failure is settled from durable evidence first
            failure = _code(exc) if isinstance(exc, Step) else str(exc) or type(exc).__name__
        if failure is not None:
            # Durable before settlement: a restart during settlement still applies this failure's policy.
            await self.set_cell(await self.load(value["provider"]), key, pending_failure={
                "code": failure, "attempt": intent["operation_id"],
                "direction": "forward" if generation in candidate else "reverse"})
        # One decision from this attempt's own record; an open attempt is replayed once through recovery.
        status, data = await self.settle(await self.load(value["provider"]), key, intent["operation_id"])
        detail = receipt_detail((json.dumps(data),)) if data else {}
        if status == "conflict":
            raise Step(CONFLICT, cell=key, attempt=intent["operation_id"], cause=failure or "conflict")
        if status == "open":
            # Its effect is unknown: keep the exact intent and park; nothing may revert over it.
            raise Step(UNRESOLVED, cell=key, attempt=intent["operation_id"], cause=failure or "unsettled", **detail)
        value = await self.load(value["provider"])
        if status == "committed":
            bound = data["result"]["binding"]["generation"]
            await self.set_cell(value, key, repin_intent=None, generation=bound)
            if failure is None or failure in TRANSPORT:
                return data["result"]
            # A substantive failure keeps its policy; the committed binding is reverted by that policy.
            raise Step(failure, **detail)
        # Never committed: not a rolled cell. Its id stays burned in used_generations.
        kept = [g for g in value["cells"][key].get("candidate_generations") or [] if g != generation]
        await self.set_cell(value, key, candidate_generations=kept, repin_intent=None)
        raise Step(failure or "account_repin_execution_unresolved", **detail)

    async def settle(self, value, key, attempt):
        """Settle one owned attempt: read its record; if open, replay the exact stored request once
        through the authorized repin recovery (never a fresh dispatch), then read it again."""
        cell = value["cells"][key]
        generation = attempt[len(value["operation_id"]) + 1:]

        def read(a):
            return attempt_status(a, cell["host"], value["provider"], cell["account"], attempt, generation,
                                  cell.get("repin_intent"))
        status, data = await self.runtime.run(read)
        if status == "open":
            try:
                await self.effects.repin({**data["arguments"], "_auth_context": {}},
                                         self.repin_authority(value["provider"], value["operation_id"]))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the record decides
                log.warning("subsystem=provider_cli_upgrade action=settle_replay_failed attempt=%s code=%s", attempt, _code(exc))
            status, data = await self.runtime.run(read)
        return status, data

    async def settle_cell(self, provider, key):
        """Settle every attempt the operation owns on one cell, in order. An attempt that stays open
        is kept as the cell's exact intent and parks the operation."""
        value = await self.load(provider)
        for generation in value["cells"][key].get("used_generations") or []:
            attempt = value["operation_id"] + "-" + generation
            status, data = await self.settle(await self.load(provider), key, attempt)
            if status == "conflict":
                # The saved intent is kept as it is; the record is never interpreted.
                raise Step(CONFLICT, cell=key, attempt=attempt)
            if status == "open":
                await self.set_cell(await self.load(provider), key, repin_intent=data["arguments"])
                raise Step(UNRESOLVED, cell=key, attempt=attempt, cause=data.get("park_reason") or "unsettled")
            if status != "committed":
                value = await self.load(provider)
                kept = [g for g in value["cells"][key].get("candidate_generations") or [] if g != generation]
                if kept != (value["cells"][key].get("candidate_generations") or []):
                    await self.set_cell(value, key, candidate_generations=kept)
        value = await self.load(provider)
        if value["cells"][key].get("repin_intent"):
            await self.set_cell(value, key, repin_intent=None)

    async def roll_once(self, value, key):
        provider, cell = value["provider"], value["cells"][key]
        host = cell["host"]
        if await self.effects.seats(host, provider, cell["account"]):
            raise Step("upgrade_home_busy")
        hold = await self.take_hold(value, host)
        value = await self.set_cell(await self.load(provider), key, state="rolling")
        stopped = False
        failure = None
        try:
            # A seat that appeared between the empty check and the hold makes this a retry.
            if await self.effects.seats(host, provider, cell["account"]):
                raise Step("upgrade_home_busy")
            await self.drained_launches(host, provider)
            if not await self.hold_is(host, hold):
                raise Step("upgrade_hold_lost")
            await self.forward_ok(provider, value["operation_id"])
            value = await self.set_cell(await self.load(provider), key, intent="services_down", services_down=True,
                                        forward=True)
            stopped = True
            await self.effects.services(host, provider, value["operation_id"] + "-" + host, stop=True)
            release = self.release_for(value, host)
            if not await self.hold_is(host, hold):
                raise Step("upgrade_hold_lost")
            # The select's journal id is recorded before dispatch; every restore uses that same id.
            select_op = self.select_id(value, key)
            await self.forward_ok(provider, value["operation_id"])
            value = await self.set_cell(await self.load(provider), key, intent="selected",
                                        release_select={"op": select_op, "confirmed": False}, forward=True)
            await self.effects.select(host, provider, cell["account"], select_op, release=release)
            value = await self.set_cell(await self.load(provider), key,
                                        release_select={"op": select_op, "confirmed": True})
            if not await self.hold_is(host, hold):
                raise Step("upgrade_hold_lost")
            pin = await self.target_pin(value)
            value = await self.forward_ok(provider, value["operation_id"])
            await self.repin_to(value, key, pin, "provider upgrade " + value["operation_id"], forward=True)
            if not await self.hold_is(host, hold):
                raise Step("upgrade_hold_lost")
            await self.run_canary(await self.forward_ok(provider, value["operation_id"]), key, hold)
            value = await self.set_cell(await self.load(provider), key, state="rolled", intent=None, seats=[],
                                        pending_failure=None)
        except Step as exc:
            failure = exc
            if exc.code.startswith("upgrade_canary") or classify(exc.code) == "hard":
                # Reread the hold: a canary failing after its hold was replaced is a retry.
                if exc.code.startswith("upgrade_canary") and not await self.hold_is(host, hold):
                    failure = Step("upgrade_canary_hold_lost")
            if exc.code not in (UNRESOLVED, CONFLICT, SUPERSEDED):
                await self.revert_or_defer(provider, key, hold)
        except Exception as exc:  # noqa: BLE001
            failure = Step(str(exc) or type(exc).__name__)
            await self.revert_or_defer(provider, key, hold)
        finally:
            try:
                if stopped:
                    await self.start_services(await self.load(provider), host)
                    await self.set_cell(await self.load(provider), key, services_down=None)
            finally:
                await self.drop_hold(await self.load(provider), host)  # also when the restart failed
        if failure is not None:
            raise failure

    async def forward_ok(self, provider, operation_id):
        """New forward work starts only while this same operation is still rolling."""
        value = await self.load(provider)
        if not is_open(value) or value["operation_id"] != operation_id or value["state"] != "rolling":
            raise Step(SUPERSEDED)
        return value

    def select_id(self, value, key):
        return value["operation_id"] + "-select-" + key.replace(":", "-") + "-" + str(
            len(value["cells"][key].get("used_generations") or []))

    def release_for(self, value, host):
        platform = self.effects.platform(host) or next(iter(value["staging"].get(host, {})), None)
        receipt = (value.get("staging") or {}).get(host, {}).get(platform)
        if receipt is None:
            raise Step("release_not_staged", host=host)
        return {k: receipt[k] for k in ("provider", "version", "platform", "executable", "resource_root", "artifact")}

    async def target_pin(self, value):
        from provider_cli_pin import current
        active = await self.runtime.run(current)
        if value["mode"].get("catch_up"):
            return active
        pin = await self.runtime.run(lambda a: effective(a.conn, value["provider"], active))
        if pin is None:
            raise Step("provider_entry_changed")
        return pin

    async def start_services(self, value, host):
        for attempt in range(START_ATTEMPTS):
            try:
                await self.effects.services(host, value["provider"], value["operation_id"] + "-" + host, stop=False)
                return
            except Exception:  # noqa: BLE001
                await self.sleep(5)
        raise Step("maintenance_service_start_failed", host=host)

    async def restore_select(self, value, key):
        """Put the cell's host config back from the journal its select wrote, under that select's own id.
        A confirmed select must prove the restore. An unconfirmed one may never have reached the helper,
        which journals before it writes, so a missing journal there means config never changed."""
        record = value["cells"][key].get("release_select")
        if not record:
            return
        cell = value["cells"][key]
        result = await self.effects.select(cell["host"], value["provider"], cell["account"], record["op"], restore=True)
        if not (result or {}).get("restored") and record.get("confirmed"):
            raise Step("release_restore_unproven", cell=key)
        await self.set_cell(await self.load(value["provider"]), key, release_select=None)

    async def select_active(self, value, key):
        """Leave the cell's host config on the candidate release the active entry now names. A select never
        confirmed is dispatched again under its own id, so the config is proven rather than assumed."""
        cell = value["cells"][key]
        record = cell.get("release_select")
        if not (record and record.get("confirmed")):
            op = (record or {}).get("op") or self.select_id(value, key)
            value = await self.set_cell(value, key, release_select={"op": op, "confirmed": False})
            await self.effects.select(cell["host"], value["provider"], cell["account"], op,
                                      release=self.release_for(value, cell["host"]))
        await self.set_cell(await self.load(value["provider"]), key, release_select=None)

    async def revert_or_defer(self, provider, key, hold):
        """Revert now under this roll's own hold, or leave the cell `rolling` with its journal for
        recovery to settle once it owns a hold again."""
        value = await self.load(provider)
        cell = value["cells"][key]
        binding = await self.runtime.run(lambda a: a._available(a._cell(cell["host"], provider, cell["account"])))
        unresolved = [k for k, _, _ in await self.runtime.run(lambda a: owned_open(a, value)) if k == key]
        if (not cell.get("release_select") and binding.generation not in (cell.get("candidate_generations") or [])
                and not unresolved and not cell.get("repin_intent")):
            # Nothing reached the host config or the binding: no mutation to undo.
            await self.set_cell(value, key, state="pending", intent=None)
            return
        try:
            await self.revert(value, key, hold)
        except Step as exc:
            if classify(exc.code) != "retry" or exc.code in (UNRESOLVED, CONFLICT):
                raise

    async def revert(self, value, key, hold):
        """Put one cell back under `hold`: host config, then the active pin if the repin committed.
        Each host mutation first proves the hold is still this operation's and the home is drained."""
        from provider_cli_pin import current
        cell = value["cells"][key]
        try:
            await self.ready_to_mutate(cell["host"], value["provider"], cell["account"], hold)
            await self.settle_cell(value["provider"], key)
            value = await self.load(value["provider"])
            cell = value["cells"][key]
            # Settlement can await a remote replay: hold, seats and launches are proved again before each mutation.
            await self.ready_to_mutate(cell["host"], value["provider"], cell["account"], hold)
            await self.restore_select(value, key)
            await self.ready_to_mutate(cell["host"], value["provider"], cell["account"], hold)
            value = await self.load(value["provider"])
            binding = await self.runtime.run(lambda a: a._available(a._cell(cell["host"], value["provider"], cell["account"])))
            if binding.generation in (cell.get("candidate_generations") or []):
                active = await self.runtime.run(current)
                await self.repin_to(value, key, active, "provider upgrade revert " + value["operation_id"])
            value = await self.load(value["provider"])
            generations = [g for g in value["cells"][key].get("candidate_generations") or [] if g != binding.generation]
            await self.set_cell(value, key, state="reverted" if value["state"] != "rolling" else "pending",
                                candidate_generations=generations, intent=None)
        except Step as exc:
            if classify(exc.code) == "retry" or exc.code in (UNRESOLVED, CONFLICT):
                raise
            raise Step("upgrade_revert_failed", cell=key, cause=exc.code) from None
        except Exception as exc:  # noqa: BLE001
            raise Step("upgrade_revert_failed", cell=key, cause=_code(exc)) from None

    async def run_canary(self, value, key, hold):
        cell = value["cells"][key]
        from _shared.spawn_profiles import resolve_test_profile, test_prompt_tuple
        model, effort = test_prompt_tuple(value["provider"], resolve_test_profile())
        model = value["mode"].get("canary_model") or model
        binding = await self.runtime.run(lambda a: a._available(a._cell(cell["host"], value["provider"], cell["account"])))
        request, marker = canary_request(value["provider"], cell["host"], cell["account"], model, effort,
                                         secrets.token_hex(8))
        name = request["session_name"]
        canary = {"host": cell["host"], "session_name": name, "request": request, "hold": hold,
                  "account": cell["account"], "generation": binding.generation, "cell": key}
        def admit(v):
            if v["state"] != "rolling":
                raise Step(SUPERSEDED)
            return {**v, "canary": canary}
        value = await self.patch(value, admit, {"canary": key})
        try:
            async def on_seat(seat):
                current = await self.load(value["provider"])
                await self.patch(current, lambda v: {**v, "canary": {**v["canary"], "seat_generation": seat}})
            result = await self.effects.canary(value, {**request, "_marker": marker}, on_seat=on_seat)
        except Step:
            raise
        except Exception as exc:  # noqa: BLE001
            raise Step("upgrade_canary_failed", cause=_code(exc)) from None
        finally:
            value = await self.load(value["provider"])
            await self.patch(value, lambda v: {**v, "canary": None})
        admission = result.get("admission") or {}
        bound = result.get("binding") or {}
        candidate = (await self.target_pin(value))["providers"][value["provider"]]["artifacts"]
        if (bound.get("generation") != binding.generation
                or (admission.get("artifact") or {}).get("artifact") not in candidate.values()):
            raise Step("upgrade_canary_failed", reason="admission_not_candidate")
        if await self.effects.seats(cell["host"], value["provider"], cell["account"]):
            raise Step("upgrade_canary_failed", reason="home_not_empty")

    async def rolling_back(self, value):
        from provider_cli_pin import current
        prior = await self.promotion_receipt(value)
        if prior is not None:
            # The pin already committed this operation's promotion: finish it, never compensate it.
            await self.transition(value, "done", pin_revision=prior["pin"]["revision"], next_action=None)
            return False
        if value.get("park_reason") == "provider_entry_changed" or not await self.entry_unchanged(value):
            # The operation's cells follow the new active entry instead.
            active = await self.runtime.run(current)
            target = active
        else:
            target = None
        provider = value["provider"]
        await self.service_debt(provider)
        value = await self.load(provider)
        unresolved = {k for k, _, _ in await self.runtime.run(lambda a: owned_open(a, value))}
        rolled = [k for k in reversed(value["order"]) if outstanding(value["cells"][k]) or k in unresolved]
        waiting = False
        for key in rolled:
            value = await self.load(value["provider"])
            cell = value["cells"][key]
            canary = value.get("canary")
            if canary and canary.get("cell") == key:
                # This operation's own canary seat is closed first; it is not an occupant to wait for.
                await self.effects.close_canary(provider, canary)
                value = await self.patch(value, lambda v: {**v, "canary": None})
            seats = await self.effects.seats(cell["host"], value["provider"], cell["account"])
            if seats:
                await self.set_cell(value, key, seats=seats, rollback_waiting=True)
                waiting = True
                continue
            try:
                await self.unroll(value, key, target)
                self.rollback_retry.pop(provider, None)
            except Step as exc:
                if classify(exc.code) == "retry" and exc.code not in (UNRESOLVED, CONFLICT):
                    waiting = True
                    if exc.code != "upgrade_home_busy" and not exc.detail.get("other_operation"):
                        # A persistent non-seat obstacle is bounded like a forward retry, then parks with its reason.
                        op, since = self.rollback_retry.get(provider) or (None, None)
                        if op != value["operation_id"]:
                            since = self.clock()
                            self.rollback_retry[provider] = (value["operation_id"], since)
                        if self.clock() - since >= RETRY_WINDOW:
                            self.rollback_retry.pop(provider, None)
                            await self.park(await self.load(provider), exc.code, **{**exc.detail, "cell": key})
                            return False
                    continue
                await self.park(await self.load(value["provider"]), exc.code, **{**exc.detail, "cell": key})
                return False
        if waiting:
            await self.sleep(RETRY_EVERY)
            return True
        value = await self.load(provider)
        for host in list(value.get("holds") or {}):
            await self.drop_hold(value, host)  # a hold recorded before its cell started rolling
            value = await self.load(provider)
        left = [k for k, c in value["cells"].items() if outstanding({**c, "state": None})]
        if left or value.get("holds") or value.get("canary"):
            await self.sleep(RETRY_EVERY)
            return True  # durable work remains: never claim a rollback that has not happened
        cells = {k: ({**c, "state": "rolled_back"} if k in rolled else
                     {**c, "state": "pending"} if c["state"] in ("rolling", "waiting_for_drain") else c)
                 for k, c in value["cells"].items()}
        await self.transition({**value, "cells": cells}, "rolled_back", candidate=None,
                              next_action="rerun the same command to try again")
        return False

    async def unroll(self, value, key, target):
        from provider_cli_pin import current
        cell = value["cells"][key]
        host = cell["host"]
        hold = await self.take_hold(value, host)
        stopped = False
        try:
            await self.drained_launches(host, value["provider"])
            if not await self.hold_is(host, hold):
                raise Step("upgrade_hold_lost")
            stopped = True
            value = await self.set_cell(await self.load(value["provider"]), key, services_down=True)
            await self.effects.services(host, value["provider"], value["operation_id"] + "-" + host, stop=True)
            await self.ready_to_mutate(host, value["provider"], cell["account"], hold)
            await self.settle_cell(value["provider"], key)
            await self.ready_to_mutate(host, value["provider"], cell["account"], hold)
            # An active entry that moved to this candidate keeps the candidate config: the preimage would be wrong.
            keep = target is not None and target["providers"][value["provider"]] == value.get("candidate")
            if keep:
                await self.select_active(await self.load(value["provider"]), key)
            else:
                await self.restore_select(await self.load(value["provider"]), key)
            await self.ready_to_mutate(host, value["provider"], cell["account"], hold)
            value = await self.load(value["provider"])
            binding = await self.runtime.run(lambda a: a._available(a._cell(host, value["provider"], cell["account"])))
            on_candidate = binding.generation in (value["cells"][key].get("candidate_generations") or [])
            if (target is not None and not (keep and on_candidate)) or (target is None and on_candidate):
                pin = target or await self.runtime.run(current)
                await self.repin_to(value, key, pin, "provider upgrade rollback " + value["operation_id"])
            value = await self.load(value["provider"])
            await self.set_cell(value, key, state="rolled_back", candidate_generations=[], seats=[], rollback_waiting=False,
                                intent=None)
        finally:
            try:
                if stopped:
                    await self.start_services(await self.load(value["provider"]), host)
                    await self.set_cell(await self.load(value["provider"]), key, services_down=None)
            finally:
                await self.drop_hold(await self.load(value["provider"]), host)

    async def promotion_receipt(self, value):
        """This operation's committed promotion receipt, or None. A receipt under its id that does not
        name exactly this operation and candidate entry never authorizes success."""
        from provider_cli_pin import history
        operation_id = value["operation_id"] + "-promote"
        prior = await self.runtime.run(lambda a: history(a).get(operation_id))
        if prior is None:
            return None
        arguments = prior.get("arguments") or {}
        pin = prior.get("pin") or {}
        expected = arguments.get("expected_revision")
        if (arguments.get("reason") != "provider upgrade " + value["operation_id"] or not value.get("candidate")
                or (pin.get("providers") or {}).get(value["provider"]) != value["candidate"]
                or type(expected) is not int or pin.get("revision") != expected + 1):
            raise Step("upgrade_promotion_receipt_mismatch", receipt=operation_id)
        return prior

    async def promote(self, value):
        """The promotion decision, pin commit and terminal state are one serialized step under the provider
        lock: a cancel either lands first (no pin write) or finds the operation done."""
        from provider_cli_initial import set_pair
        from provider_cli_pin import current
        provider = value["provider"]
        async with self.locks[provider]:
            value = await self.load(provider)
            if not is_open(value) or value["state"] != "promoting":
                return
            if any(c["state"] == "rolling" for c in value["cells"].values()):
                await self.park(value, "upgrade_cell_unresolved")
                return
            unresolved = await self.runtime.run(lambda a: owned_open(a, value))
            if unresolved:
                step = unresolved_step(unresolved)
                await self.park(value, step.code, **step.detail)
                return
            operation_id = value["operation_id"] + "-promote"
            try:
                prior = await self.promotion_receipt(value)
                if prior is None:
                    active = await self.runtime.run(current)
                    pin = await self.runtime.run(lambda a: effective(a.conn, provider, active))
                    if pin is None:
                        await self.park(value, "provider_entry_changed")
                        return
                    message = {"pin": pin, "expected_revision": active["revision"], "operation_id": operation_id,
                               "reason": "provider upgrade " + value["operation_id"]}
                    try:
                        prior = await set_pair(self.runtime, message, recovery_principal=False)
                    except Exception:  # noqa: BLE001 - a lost reply is read back from the receipt
                        prior = await self.promotion_receipt(value)
                        if prior is None:
                            raise
            except Step as exc:
                if exc.code != "upgrade_promotion_receipt_mismatch":
                    raise
                await self.park(value, exc.code, **exc.detail)
                return
            await self.transition(value, "done", pin_revision=prior["pin"]["revision"], next_action=None)

def receipt_detail(row):
    """The failed repin's host outcome and any unexpected identity key names."""
    try:
        receipt = json.loads(row[0]).get("host_receipt") or {}
    except (TypeError, ValueError, AttributeError):
        return {}
    detail = {}
    if isinstance(receipt.get("outcome"), str):
        detail["host_outcome"] = receipt["outcome"]
    keys = receipt.get("unexpected_keys")
    if isinstance(keys, list) and all(isinstance(k, str) for k in keys):
        detail["unexpected_keys"] = sorted(keys)[:16]
    return detail


def on_entry(provider, cell, entry):
    from _shared.provider_cli_release import version as normalize
    try:
        observed = normalize(provider, cell.get("version"))
    except ValueError:
        return False
    return observed == entry["version"] and any(
        a["native_sha256"] == cell.get("executable_sha256") for a in entry["artifacts"].values())


def canonical_artifact(artifact):
    from _shared.provider_cli_release import canonical as dump
    return dump({k: artifact[k] for k in ("provenance", "native_sha256", "resource_sha256")})


def public(value):
    """The status view: states, seats, the last host outcome per cell and one next action."""
    keep = ("operation_id", "provider", "version", "state", "mode", "commissioner", "candidate", "base",
            "park_reason", "park_detail", "next_action", "reason", "pin_revision", "rehearsal_complete",
            "left_off_active_pin", "created_at", "updated_at", "failed_cell")
    cells = {k: {f: c.get(f) for f in ("host", "account", "state", "reason", "seats", "generation",
                                         "candidate_generations", "last_outcome") if c.get(f) not in (None, [])}
             for k, c in (value.get("cells") or {}).items()}
    return {**{k: value.get(k) for k in keep if value.get(k) is not None}, "cells": cells,
            "holds": sorted((value.get("holds") or {}))}
