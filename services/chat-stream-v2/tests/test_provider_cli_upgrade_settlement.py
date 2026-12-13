"""Wave 1 repin settlement: every repin an upgrade starts is settled from durable evidence before any
revert, retry, rollback, promotion or terminal write (path table rows 01-33).

Real: account runtime and a disk-backed store (reopened from disk for restarts), account_repin_state.repin
with its recovery, AccountExecutor.verify_artifact, the NativeHost helper in a private temporary root,
and the Upgrades driver. Synthetic: release stage/select/restore (a journal keyed by select id that also
switches the host cell's native), services, seats and canary, and faults injected at the executor
boundary. No live host, store or secret is touched.
"""
import asyncio
import collections
import hashlib
import json
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from provider_accounts import AccountError
from test_account_repin import host_journey
from test_account_repin_state_machine import move_pin
from test_account_runtime import AUTH

UNRESOLVED = "upgrade_repin_unresolved"
BREAK = {}  # path-specific broken outcomes, applied only by the negative controls


class Crash(BaseException):
    """A daemon death at an await: nothing after it runs, durable state stays as written."""


def host_op(op):
    """The helper's operation id for a repin attempt."""
    return hashlib.sha256(("repin:" + op).encode()).hexdigest()


class Synthetic:
    """Release, services, seats and canary around the real repin path."""

    def __init__(self, runtime, staged):
        from provider_cli_upgrade import Effects
        self.runtime = runtime
        self.real = Effects(runtime)
        self.staged = staged
        self.calls = []
        self.config = {}
        self.journal = {}
        self.services_up = True
        self.notices = []
        self.hook = None
        self.seat_map = {}
        self.canary_fail = None
        self.switch = lambda alias, release: None
        self.results = []

    async def step(self, name, **detail):
        self.calls.append((name, detail))
        if self.hook is not None:
            await self.hook(name, detail)

    def hosts(self):
        return {"host-a": True}

    def platform(self, host):
        return "darwin-arm64"

    async def stage(self, host, provider, version, platform, op):
        await self.step("stage", platform=platform)
        return {"outcome": "ok", "provider": provider, "version": version, "platform": platform,
                "artifact": self.staged[platform], "executable": f"/synthetic/{provider}/{version}/{platform}",
                "resource_root": f"/synthetic/{provider}/{version}/{platform}"}

    async def select(self, host, provider, alias, op, release=None, restore=False):
        await self.step("restore" if restore else "select", account=alias, op=op)
        if restore:
            prior = self.journal.get(op)
            if prior is None:
                return {"outcome": "ok", "restored": False}
            self.config[alias] = prior["preimage"]
            self.switch(alias, prior["preimage"])
            return {"outcome": "ok", "restored": True}
        self.journal[op] = {"preimage": self.config.get(alias)}
        self.config[alias] = release
        self.switch(alias, release)
        await self.step("selected", account=alias, op=op)
        return {"outcome": "ok"}

    async def services(self, host, provider, op, *, stop):
        await self.step("services-stop" if stop else "services-start", host=host)
        self.services_up = not stop
        return {"outcome": "ok"}

    async def repin(self, message, authority):
        await self.step("repin", account=message["account"], host=message["host"], generation=message["new_generation"],
                        operation_id=message["operation_id"])
        result = await self.real.repin(message, authority)
        self.results.append((message["operation_id"], result))
        await self.step("repin-returned", account=message["account"], generation=message["new_generation"])
        return result

    async def seats(self, host, provider, alias):
        return list(self.seat_map.get(alias, []))

    async def in_flight(self, host, provider):
        return 0

    async def unmanaged(self, host, provider, alias):
        return []

    async def canary(self, value, request, on_seat=None):
        await self.step("canary", account=request["account"])
        if self.canary_fail:
            raise AccountError(self.canary_fail)
        from provider_cli_pin import check
        bound = await self.runtime.run(lambda a: a._available(a._cell(request["host"], request["provider"], request["account"])))
        pin = await self.runtime.run(lambda a: check(a, bound))
        return {"binding": bound.public(),
                "admission": {"artifact": {"artifact": pin["providers"][bound.provider]["artifacts"]["darwin-arm64"]}}}

    async def close_canary(self, provider, canary):
        return True

    async def notify(self, stream, text, *, key):
        self.notices.append((key, text))


class Journey:
    """One upgrade over real repin machinery with fault hooks, driver restart and store reopen."""

    @classmethod
    async def open(cls, tmp_path, monkeypatch, *, aliases=("repin",), catch_up=False):
        self = cls()
        self.monkeypatch = monkeypatch
        self.db = tmp_path / "daemon.sqlite"
        (self.store, self.runtime, self.host, old, _request, self.host_calls, self.native, _logins,
         cell, pin2) = await host_journey(tmp_path, monkeypatch, database=self.db)
        from test_account_rotation import NOW
        self.now = NOW
        self.runtime.clock = self.clock
        self.provider = old.provider
        self.aliases = list(aliases)
        await self.store.submit(lambda c: (c.execute("DELETE FROM v2_spawn_admission_hold"), c.commit()))
        old_bin = tmp_path / "old-native"
        natives = {"old": dict(executable=str(old_bin), executable_sha256=hashlib.sha256(old_bin.read_bytes()).hexdigest(),
                               resource_root=str(old_bin), version=old.version),
                   "new": {k: cell[k] for k in ("executable", "executable_sha256", "resource_root", "version")}}
        cell["native_versions"] = {natives["old"]["executable"]: old.version, cell["executable"]: cell["version"]}
        if len(aliases) > 1:
            from test_account_rotation import observation
            # Each fixture login has its own provider identity.
            self.host.observation = lambda b: dict(observation(b), provider_id="native-" + b.alias, pool_id="pool-repin")
            for alias in aliases[1:]:
                second = dict(cell, **natives["old"], expected_provider_id="native-" + alias)
                self.host.config["cells"][self.provider + ":" + alias] = second
                mutation = self.host.config.pop("mutation_clearance", None)
                enrolled = self.host.handle("enroll", provider=self.provider, alias=alias, expected_generation="unenrolled",
                                            operation_id="initial-" + alias, generation="initial")
                assert enrolled["outcome"] == "ok", enrolled
                if mutation:
                    self.host.config["mutation_clearance"] = mutation
                bound = self.host.registry.active(self.provider, alias, "host-a")
                await self.runtime.run(lambda a, b=bound: a.register(b))
            # The non-default cell rolls first: "repin" rolls, then a later cell's failure drives rollback.
            await self.runtime.run(lambda a: a.set_default(host="host-a", provider=self.provider, alias=aliases[1]))
        if not catch_up:
            await move_pin(self.runtime, pin2, 3, old=old)
        self.entry = pin2["providers"][self.provider]
        self.old = old
        self.effects = Synthetic(self.runtime, self.entry["artifacts"])
        new_hash = natives["new"]["executable_sha256"]

        def switch(alias, release):
            # The host cell serves whichever native release-select last put in place.
            chosen = "new" if release and release["artifact"]["native_sha256"] == new_hash else "old"
            self.host.config["cells"][self.provider + ":" + alias].update(natives[chosen])
        self.effects.switch = switch
        if not catch_up:
            for alias in aliases:
                switch(alias, None)
        # Each native turn is attributed to the helper operation that ran it.
        self.turn_log = []
        self.current_op = None
        handle = self.host.handle

        def attributed(action, **kw):
            self.current_op = kw.get("operation_id")
            try:
                return handle(action, **kw)
            finally:
                self.current_op = None
        self.host.handle = attributed
        import provider_account_host
        turn = provider_account_host.minimal_turn

        def counted(*args, **kwargs):
            self.turn_log.append(self.current_op)
            return turn(*args, **kwargs)
        monkeypatch.setattr(provider_account_host, "minimal_turn", counted)
        self.faults = {}
        self.cycles = 0
        self.execute = self.runtime.executor.execute
        self.runtime.executor.execute = self.faulted
        self.upgrades = self.driver()
        return self

    def clock(self):
        return self.now

    async def faulted(self, account, action, op, generation=None, **kw):
        fault = self.faults.get(action)
        if fault is not None:
            return await fault(self.execute, account, action, op, generation, **kw)
        return await self.execute(account, action, op, generation, **kw)

    def driver(self):
        from provider_cli_upgrade import Upgrades
        upgrades = Upgrades(self.runtime, self.effects, sleep=self.sleep, clock=self.clock)
        self.runtime._upgrades = upgrades
        cells = upgrades.cells

        async def fixture_cells(provider):
            # Only host-backed fixture cells roll; the runtime fixture's other accounts have no host.
            return {k: (c if c["account"] in self.aliases else {**c, "state": "skipped", "reason": "not_in_fixture"})
                    for k, c in (await cells(provider)).items()}
        upgrades.cells = fixture_cells
        return upgrades

    async def sleep(self, seconds):
        self.cycles += 1
        if self.cycles > 400:
            raise Crash("driver_spin")
        self.now += seconds
        await asyncio.sleep(0)

    async def start(self, **extra):
        version = self.entry["version"]
        started = await self.upgrades.start({"provider": self.provider, "version": version, **extra}, AUTH)
        await self.idle()
        return started

    async def idle(self):
        task = self.upgrades.tasks.get(self.provider)
        if task is None:
            return None
        await asyncio.wait([task], timeout=60)
        assert task.done(), "driver did not settle"
        if task.cancelled():
            return asyncio.CancelledError()
        exc = task.exception()
        if exc is not None and not isinstance(exc, Crash):
            raise exc
        return exc

    async def reopen(self):
        """A daemon restart: the store is closed and reopened from disk under a fresh runtime and driver."""
        import test_account_runtime as fixture
        from account_executor import AccountExecutor
        self.upgrades.stopping = True
        self.store.stop()
        store = fixture.Store(str(self.db))
        store.start()
        sessions = fixture.assemble_sessions(store, local_host="host-a")
        runtime = fixture.AccountRuntime(store, sessions, policy=fixture.policy(), clock=self.clock)
        composite = SimpleNamespace(enabled=True, env_config=SimpleNamespace(direct_primary=True, name="front-desk"),
                                    _env_binding=lambda: {"stream_id": AUTH["stream_id"], "generation": AUTH["session_generation"]})
        runtime.attach(SimpleNamespace(assistant_composite=composite, handlers={}), SimpleNamespace(), SimpleNamespace())
        runtime.executor = AccountExecutor(runtime, None, execute=self.faulted)
        self.store, self.runtime = store, runtime
        from provider_cli_upgrade import Effects
        self.effects.runtime = runtime
        self.effects.real = Effects(runtime)
        self.reopened = getattr(self, "reopened", 0) + 1
        self.upgrades = self.driver()
        await self.upgrades.resume()
        return await self.idle()

    def turns(self):
        return len(self.turn_log)

    async def central(self, alias="repin"):
        return await self.runtime.run(lambda a: a._available(a._cell("host-a", self.provider, alias)))

    def host_generation(self, alias="repin"):
        return self.host.registry.active(self.provider, alias, "host-a").generation

    async def record(self):
        return await self.upgrades.load(self.provider)

    def key(self, alias, op):
        return "repin:" + ":".join(("host-a", self.provider, alias, op))

    async def attempt(self, alias, op):
        """(status, arguments, disposition) of one exact repin record."""
        from account_repin_state import resolved, get, EFFECT
        key = self.key(alias, op)

        def read(a):
            row = a.conn.execute("SELECT state,data FROM v2_account_recovery WHERE binding_key=?", (key,)).fetchone()
            if not row:
                return "absent", None, None
            data = json.loads(row["data"])
            effect = (get(a, EFFECT + key) or {}).get("disposition")
            if data.get("status") == "done":
                return "committed", data.get("arguments"), effect
            try:
                return ("settled" if resolved(a, key) else "open"), data.get("arguments"), effect
            except AccountError:
                return "open", data.get("arguments"), effect
        return await self.runtime.run(read)

    async def attempts(self, value=None, alias="repin"):
        value = value or await self.record()
        cell = value["cells"]["host-a:" + alias]
        out = {}
        for generation in cell.get("used_generations") or []:
            out[generation] = (await self.attempt(alias, value["operation_id"] + "-" + generation))[0]
        return out

    async def causes(self, alias="repin"):
        from account_repin_state import causes
        ref = {"host": "host-a", "provider": self.provider, "account": alias}
        return await self.runtime.run(lambda a: [(c["cause"], c["reason"], c["operation_id"]) for c in causes(a, ref)])

    async def receipt(self, value=None):
        from provider_cli_upgrade import RECEIPT
        value = value or await self.record()
        return await self.runtime.run(lambda a: a.conn.execute(
            "SELECT state,data FROM v2_account_recovery WHERE binding_key=?", (RECEIPT + value["operation_id"],)).fetchone())

    async def holds(self, reason=None):
        rows = await self.store.submit(lambda c: [r[0] for r in c.execute("SELECT reason FROM v2_spawn_admission_hold")])
        return [r for r in rows if reason is None or r == reason]

    async def snapshot(self, alias="repin"):
        value = await self.record()
        cell = (value or {}).get("cells", {}).get("host-a:" + alias, {})
        return {"state": (value or {}).get("state"), "park_reason": (value or {}).get("park_reason"),
                "next_action": (value or {}).get("next_action"), "cell_state": cell.get("state"),
                "repin_intent": cell.get("repin_intent"), "candidate_generations": cell.get("candidate_generations"),
                "host": self.host_generation(alias), "central": (await self.central(alias)).generation,
                "attempts": await self.attempts(value, alias) if value else {},
                "causes": await self.causes(alias), "holds": await self.holds(),
                "services_up": self.effects.services_up, "turns": self.turns()}

    def close(self):
        self.upgrades.stopping = True
        self.store.stop()


async def check(j, *, aliases=None):
    """The settlement oracle. Ownership is exact: the operation owns precisely the attempt ids
    <operation_id>-<burned generation> on its own cells, each with exact host, provider, account and
    generation. Each owned attempt runs at most one native turn. An open owned attempt is tracked by an
    exactly equal repin intent and blocks every terminal state; a promoting record is open until its
    terminal receipt commits. A park keeps an actionable, specific cause. Cleanup is complete."""
    from provider_cli_upgrade import TERMINAL
    value = await j.record()
    op = value["operation_id"]
    terminal = value["state"] in TERMINAL
    receipt = await j.receipt(value)
    if terminal:
        assert receipt is not None and json.loads(receipt[1])["state"] == value["state"], ("terminal without its receipt", value["state"])
    else:
        assert receipt is None, ("terminal receipt on an open operation", value["state"])
    turns = collections.Counter(j.turn_log)
    for alias in aliases or j.aliases:
        cell = value["cells"]["host-a:" + alias]
        snap = await j.snapshot(alias)
        owned = {op + "-" + g: g for g in cell.get("used_generations") or []}
        open_ = {}
        for attempt_id, generation in owned.items():
            status, arguments, effect = await j.attempt(alias, attempt_id)
            if arguments is not None:
                assert (arguments["operation_id"], arguments["host"], arguments["provider"], arguments["account"],
                        arguments["new_generation"]) == (attempt_id, "host-a", j.provider, alias, generation), (
                    "owned record with foreign scope", attempt_id, arguments)
            ran = turns[host_op(attempt_id)]
            assert ran <= 1, ("an attempt ran more than one native turn", attempt_id, ran)
            if status == "absent":
                assert ran == 0, ("a turn for an attempt that was never dispatched", attempt_id, status)
            if status == "open":
                open_[attempt_id] = arguments
        owned_causes = [c for c in snap["causes"] if c[2] in owned]
        if terminal:
            assert not open_ and not owned_causes, ("terminal with an unresolved owned repin", alias, snap)
            assert snap["host"] == snap["central"], ("terminal with host and central apart", alias, snap)
        if open_ or snap["host"] != snap["central"]:
            assert not terminal, ("split or open repin at a terminal state", alias, snap)
            assert len(open_) == 1, ("host and central apart without exactly one open owned attempt", alias, snap)
            (attempt_id, arguments), = open_.items()
            intent = {k: v for k, v in (cell.get("repin_intent") or {}).items() if k != "_auth_context"}
            assert intent == arguments, ("open repin not tracked by its exact intent", alias, attempt_id, intent)
        if snap["central"] in (snap["candidate_generations"] or []):
            assert snap["attempts"].get(snap["central"]) == "committed", ("candidate without a central commit", snap)
    if value["state"] == "parked":
        assert value.get("next_action") and "multiple values" not in str(value.get("park_reason")), (
            "park without a usable cause and next action", value.get("park_reason"))
    if terminal or value["state"] == "parked":
        assert await j.holds("provider upgrade " + op) == [], ("owned hold left behind", value["state"])
        assert j.effects.services_up, ("services left down", value["state"])


async def broken_point(j, row):
    """Negative controls replace a correct outcome with the row's broken one here."""
    mutate = BREAK.get(row)
    if mutate is not None:
        await mutate(j)


def run(coro):
    asyncio.run(coro)


async def active_pin(j):
    from provider_cli_pin import current
    return await j.runtime.run(current)


async def pin_history(j):
    from provider_cli_pin import history
    return await j.runtime.run(lambda a: history(a))


async def converged_to_active(j, alias="repin"):
    """The cell's central binding is on the active entry's version and native artifact."""
    from _shared.provider_cli_release import version as normalize
    active = (await active_pin(j))["providers"][j.provider]
    bound = await j.central(alias)
    assert normalize(j.provider, bound.version) == active["version"], ("not on the active version", bound.version)
    assert bound.executable_sha256 in {a["native_sha256"] for a in active["artifacts"].values()}, "not on the active artifact"
    assert j.host_generation(alias) == bound.generation


# -- faults at the executor boundary ------------------------------------------------------------------

def after_host(code):
    """The host repin commits; the reply is replaced by an error."""
    async def fault(execute, account, action, op, generation, **kw):
        await execute(account, action, op, generation, **kw)
        raise AccountError(code)
    return fault


def before_host(code):
    async def fault(execute, account, action, op, generation, **kw):
        raise AccountError(code)
    return fault


def stale_proof(times=None, seen=None):
    """The host's artifact proof names another helper code identity (R1), `times` times or always."""
    left = [times]

    async def fault(execute, account, action, op, generation, **kw):
        result = await execute(account, action, op, generation, **kw)
        if left[0] is None or left[0] > 0:
            if left[0] is not None:
                left[0] -= 1
            if seen is not None:
                seen.append((account.alias, (kw.get("pin") or {}).get("revision")))
            return {**result, "code_identity": "synthetic-stale-helper-identity"}
        return result
    return fault


def crash_after_host():
    async def fault(execute, account, action, op, generation, **kw):
        await execute(account, action, op, generation, **kw)
        raise Crash("after host repin")
    return fault


def once(fault):
    used = [False]

    async def wrapper(execute, account, action, op, generation, **kw):
        if used[0]:
            return await execute(account, action, op, generation, **kw)
        used[0] = True
        return await fault(execute, account, action, op, generation, **kw)
    return wrapper


def reverse_only(fault):
    """Apply `fault` only to a repin whose target is the active (old) entry, revision 3."""
    async def wrapper(execute, account, action, op, generation, **kw):
        if (kw.get("pin") or {}).get("revision") == 3:
            return await fault(execute, account, action, op, generation, **kw)
        return await execute(account, action, op, generation, **kw)
    return wrapper


# -- broken outcomes used by the negative controls -------------------------------------------------------

async def first_attempt(j, alias="repin"):
    value = await j.record()
    generation = value["cells"]["host-a:" + alias]["used_generations"][0]
    return value["operation_id"] + "-" + generation


async def reopen_record(j, op, alias="repin"):
    """Rewrite an owned record as an open, parked attempt (the attempt was never actually settled)."""
    key = j.key(alias, op)

    def write(a):
        data = json.loads(a.conn.execute("SELECT data FROM v2_account_recovery WHERE binding_key=?", (key,)).fetchone()[0])
        data.update(status="parked", park_reason="provider_cli_pin_mismatch")
        data.pop("result", None)
        a.conn.execute("UPDATE v2_account_recovery SET state='parked',data=? WHERE binding_key=?", (json.dumps(data), key))
        a.conn.execute("DELETE FROM v2_account_recovery WHERE binding_key=?", ("repin-resolved:" + key,))
        a.conn.commit()
    await j.runtime.run(write)


async def extra_turn(j, alias="repin", index=0):
    value = await j.record()
    generation = value["cells"]["host-a:" + alias]["used_generations"][index]
    j.turn_log.append(host_op(value["operation_id"] + "-" + generation))


async def raw(j, mutate):
    from provider_cli_upgrade import save
    value = await j.record()

    def write(a):
        save(a.conn, mutate(json.loads(json.dumps(value))))
        a.conn.commit()
    await j.runtime.run(write)


async def plant_open_attempt(j, *, alias="repin", track=False):
    """Copy the committed forward record into an owned, parked, host-split attempt."""
    from provider_cli_upgrade import save
    value = await j.record()
    cell = value["cells"]["host-a:" + alias]
    committed = cell["used_generations"][0]
    ghost = committed[:-1] + "9"
    old_key = j.key(alias, value["operation_id"] + "-" + committed)
    new_op = value["operation_id"] + "-" + ghost

    def plant(a):
        data = json.loads(a.conn.execute("SELECT data FROM v2_account_recovery WHERE binding_key=?", (old_key,)).fetchone()[0])
        data["arguments"] = {**data["arguments"], "new_generation": ghost, "operation_id": new_op}
        data.update(status="parked", park_reason="provider_cli_pin_mismatch")
        data.pop("result", None)
        a.conn.execute("INSERT INTO v2_account_recovery VALUES (?,?,?)", (j.key(alias, new_op), "parked", json.dumps(data)))
        cells = dict(value["cells"])
        cells["host-a:" + alias] = {**cell, "used_generations": cell["used_generations"] + [ghost],
                                    **({"repin_intent": data["arguments"]} if track else {})}
        save(a.conn, {**value, "cells": cells})
        a.conn.commit()
    await j.runtime.run(plant)


# == rows ==================================================================================================

def test_row01_crash_after_select_journal_reopens_and_restores_with_the_same_select_id(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            async def hook(name, detail):
                if name == "selected":
                    j.effects.hook = None
                    raise Crash("after select journal")
            j.effects.hook = hook
            await j.start()
            assert await j.reopen() is None and j.reopened == 1
            await broken_point(j, "01")
            selects = [d["op"] for n, d in j.effects.calls if n == "select"]
            restores = [d["op"] for n, d in j.effects.calls if n == "restore"]
            assert restores and set(restores) <= set(selects), ("restore under another select id", restores, selects)
            await check(j)
        finally:
            j.close()
    run(go())


def test_row02_refusal_before_reservation_burns_the_id_and_settles_clean(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            import account_repin_state

            def refuse(a, value, now, auth=None, *, reserve=True):
                raise AccountError("account_repin_target_mismatch")
            monkeypatch.setattr(account_repin_state, "_begin", refuse)
            await j.start()
            await broken_point(j, "02")
            snap = await j.snapshot()
            assert set(snap["attempts"].values()) == {"absent"}
            assert snap["host"] == snap["central"] == j.old.generation
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("where", ["permit", "execute"])
def test_row03_pending_reservation_then_crash_before_execute_reopens_and_settles(tmp_path, monkeypatch, where):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            action = "mutation-reserve" if where == "permit" else "repin"

            async def die(execute, account, a, op, generation, **kw):
                j.faults.pop(action)
                raise Crash("before " + where)
            j.faults[action] = die
            await j.start()
            assert j.turns() == 0
            await j.reopen()
            await broken_point(j, "03")
            await check(j)
        finally:
            j.close()
    run(go())


def test_row04_host_minimal_turn_failure_is_settled_not_left_as_an_unresolved_cause(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            import provider_account_host

            def fail(*args, **kwargs):
                raise AccountError("provider_cli_pin_mismatch")
            monkeypatch.setattr(provider_account_host, "minimal_turn", fail)
            await j.start()
            await broken_point(j, "04")
            await check(j)
        finally:
            j.close()
    run(go())


def test_row05_host_unreachable_after_host_commit_keeps_the_attempt_and_never_turns_twice(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.faults["repin"] = once(after_host("account_host_unreachable"))
            await j.start()
            await check(j)
        finally:
            j.close()
    run(go())


def test_row06_stale_generation_at_the_host_is_a_zero_effect_refusal(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            async def stale(execute, account, action, op, generation, **kw):
                return await execute(replace(account, generation="stale-generation"), action, op, generation, **kw)
            j.faults["repin"] = stale
            await j.start()
            await broken_point(j, "06")
            snap = await j.snapshot()
            assert snap["host"] == snap["central"] == j.old.generation
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("reply", ["timeout", "malformed", "ordinary_error"])
def test_row07_host_success_then_lost_or_bad_reply_keeps_the_exact_attempt(tmp_path, monkeypatch, reply):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            if reply == "malformed":
                async def bad(execute, account, action, op, generation, **kw):
                    j.faults.pop("repin")
                    await execute(account, action, op, generation, **kw)
                    return ["truncated"]
                j.faults["repin"] = bad
            else:
                j.faults["repin"] = once(after_host("provider_timeout" if reply == "timeout" else "account_store_unavailable"))
            await j.start()
            await check(j)
        finally:
            j.close()
    run(go())


def test_row08_recovery_interrupted_during_inspection_reopens_and_resumes_once(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.faults["repin"] = once(after_host("provider_timeout"))
            inspected = [0]

            async def inspect(execute, account, action, op, generation, **kw):
                inspected[0] += 1
                if inspected[0] == 1:
                    raise Crash("during inspection")
                return await execute(account, action, op, generation, **kw)
            j.faults["repin-inspect"] = inspect
            await j.start()
            await j.reopen()
            await j.reopen()
            assert inspected[0] >= 2
            await broken_point(j, "08")
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("direction", ["forward", "revert", "rollback"])
def test_row09_r1_host_success_then_proof_rejection_is_owned_until_settled(tmp_path, monkeypatch, direction):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch, aliases=("repin",) if direction != "rollback" else ("repin", "second"))
        try:
            seen = []
            if direction == "forward":
                j.faults["verify-artifact"] = stale_proof(seen=seen)
            elif direction == "revert":
                j.effects.canary_fail = "upgrade_canary_failed"
                j.faults["verify-artifact"] = reverse_only(stale_proof(seen=seen))
            else:
                # "repin" rolls; the second cell then fails hard and the rollback of "repin" hits R1.
                j.faults["verify-artifact"] = reverse_only(stale_proof(seen=seen))
            await j.start()
            # The fault fired on the intended cell and direction (pin revision 4 forward, 3 reverse).
            assert seen and seen[0] == ("repin", 4 if direction == "forward" else 3), seen
            if direction != "forward":
                repins = [d["account"] for n, d in j.effects.calls if n == "repin"]
                assert repins[0] == "repin" and repins.count("repin") >= 2, repins
            await check(j)
        finally:
            j.close()
    run(go())


def test_row09_transient_proof_failure_settles_by_replay_then_reverts_without_advancing_the_pin(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.faults["verify-artifact"] = stale_proof(times=1)
            await j.start()
            value = await j.record()
            first = await first_attempt(j)
            # The replay settles the original attempt (one native turn, committed), the hard artifact
            # mismatch still governs: a distinct reverse request restores the active entry.
            assert (await j.attempt("repin", first))[0] == "committed"
            assert collections.Counter(j.turn_log)[host_op(first)] == 1
            assert value["state"] == "rolled_back" and value.get("reason") == "provider_cli_pin_mismatch", (value["state"], value.get("reason"))
            assert (await active_pin(j))["revision"] == 3 and value["operation_id"] + "-promote" not in await pin_history(j)
            await converged_to_active(j)
            await check(j)
        finally:
            j.close()
    run(go())


def test_row04_one_native_turn_then_failure_before_the_registry_switch_has_no_registry_effect(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            import provider_account_host
            turn = provider_account_host.minimal_turn

            def after_turn(*args, **kwargs):
                turn(*args, **kwargs)  # H217 runs one native turn; H220-224 never run
                raise AccountError("provider_timeout")
            monkeypatch.setattr(provider_account_host, "minimal_turn", after_turn)
            await j.start()
            first = await first_attempt(j)
            assert collections.Counter(j.turn_log)[host_op(first)] == 1
            assert j.host_generation() == j.old.generation == (await j.central()).generation
            assert (await j.attempt("repin", first))[0] in {"settled", "absent"} or (await j.record())["state"] == "parked"
            await check(j)
        finally:
            j.close()
    run(go())


def test_row09_contrast_same_error_before_dispatch_reverts_clean(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            import provider_cli_artifact

            def refuse(*args, **kwargs):
                raise AccountError("provider_cli_pin_mismatch")
            monkeypatch.setattr(provider_cli_artifact, "verify", refuse)
            await j.start()
            snap = await j.snapshot()
            assert snap["state"] == "rolled_back" and snap["host"] == snap["central"] == j.old.generation
            await check(j)
        finally:
            j.close()
    run(go())


def test_row10_post_dispatch_status_mismatch_preserves_the_attempt(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            seen = [0]

            async def status(execute, account, action, op, generation, **kw):
                result = await execute(account, action, op, generation, **kw)
                if j.turns() and seen[0] == 0:
                    seen[0] += 1
                    return {**result, "binding": {**result["binding"], "generation": "elsewhere"}}
                return result
            j.faults["recovery-status"] = status
            await j.start()
            assert seen[0] == 1
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("where", ["before_commit", "inside_after_write"])
def test_row11_central_commit_failure_rolls_back_atomically_and_leaves_the_host_effect_owned(tmp_path, monkeypatch, where):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            import account_repin_state
            proof = []
            used = [False]
            if where == "before_commit":
                real = account_repin_state._commit

                def failing(a, state, receipt, links, proof_, now):
                    if not used[0]:
                        used[0] = True
                        raise AccountError("account_store_unavailable")
                    return real(a, state, receipt, links, proof_, now)
                monkeypatch.setattr(account_repin_state, "_commit", failing)
            else:
                # Fail inside the commit transaction after the new binding is registered.
                put, commit = account_repin_state.put, account_repin_state._commit

                def failing_put(a, key, *args, **kwargs):
                    if key.startswith("repin-lineage:") and not used[0]:
                        used[0] = True
                        raise AccountError("account_store_unavailable")
                    return put(a, key, *args, **kwargs)

                def observed(a, state, receipt, links, proof_, now):
                    try:
                        return commit(a, state, receipt, links, proof_, now)
                    except AccountError:
                        # Atomic: the registered successor and the done record are both rolled back.
                        arguments = state["arguments"]
                        new_key = ":".join(arguments[k] for k in ("host", "provider", "account", "new_generation"))
                        row = a.conn.execute("SELECT state FROM v2_account_recovery WHERE binding_key=?",
                                             ("repin:" + ":".join(arguments[k] for k in ("host", "provider", "account", "operation_id")),)).fetchone()
                        proof.append((a.bound(new_key), row[0] if row else None))
                        raise
                monkeypatch.setattr(account_repin_state, "put", failing_put)
                monkeypatch.setattr(account_repin_state, "_commit", observed)
            await j.start()
            assert used[0]
            if where == "inside_after_write":
                assert proof and proof[0][0] is None and proof[0][1] != "done", proof
            await check(j)
        finally:
            j.close()
    run(go())


def test_row12_lost_upgrade_record_write_after_central_commit_reopens_and_adopts_once(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            async def hook(name, detail):
                if name == "repin-returned":
                    j.effects.hook = None
                    raise Crash("after central commit")
            j.effects.hook = hook
            await j.start()
            await j.reopen()
            await broken_point(j, "12")
            await check(j)
        finally:
            j.close()
    run(go())


def test_row13_inspection_unavailable_keeps_the_intent_and_parks(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.faults["repin"] = once(after_host("provider_timeout"))
            j.faults["repin-inspect"] = before_host("account_host_unreachable")
            await j.start()
            await check(j)
        finally:
            j.close()
    run(go())


def test_row14_zero_effect_with_lost_settle_reply_stays_open_until_settled(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.faults["repin"] = once(before_host("provider_timeout"))
            j.faults["repin-settle"] = once(after_host("provider_timeout"))
            await j.start()
            await broken_point(j, "14")
            await check(j)
        finally:
            j.close()
    run(go())


def test_row15_settled_zero_replay_returns_historical_and_never_substitutes_the_generation(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            # A zero attempt is settled durably; the operation then continues on a fresh attempt.
            j.faults["repin"] = once(before_host("provider_timeout"))
            await j.start()
            await broken_point(j, "15")
            value = await j.record()
            first = await first_attempt(j)
            status, arguments, effect = await j.attempt("repin", first)
            assert status == "settled" and effect == "sealed_non_split", (status, effect)
            # Replaying the exact settled request returns the historical settlement, with no binding...
            await j.store.set_spawn_admission_hold("host-a", held_until=j.now + 100, reason="provider upgrade " + value["operation_id"])
            from account_repin_state import repin
            replayed = await repin(j.runtime.executor, {**arguments, "_auth_context": AUTH}, AUTH)  # front-desk authority
            await j.store.submit(lambda c: (c.execute("DELETE FROM v2_spawn_admission_hold"), c.commit()))
            assert replayed.get("historical") and replayed.get("outcome") == "settled" and "binding" not in replayed, replayed
            # ...and the operation never substituted the requested generation for that absent result.
            cell = value["cells"]["host-a:repin"]
            assert cell.get("generation") != arguments["new_generation"], ("substituted generation", cell)
            assert (await j.central()).generation != arguments["new_generation"]
            await check(j)
        finally:
            j.close()
    run(go())


def test_row16_fresh_ordinary_request_cannot_clear_a_split(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.faults["verify-artifact"] = stale_proof()
            await j.start()
            assert any(c[0] == "split" for c in await j.causes())
            # Product control: a fresh ordinary repin on the split cell is refused before any turn.
            turns = j.turns()
            await j.store.set_spawn_admission_hold("host-a", held_until=j.now + 100, reason="fresh request")
            from provider_cli_pin import digest
            active = await active_pin(j)
            with pytest.raises(Exception, match="reconciliation_required|account_mutation_unresolved"):
                await j.runtime.operation({"action": "repin", "host": "host-a", "provider": j.provider, "account": "repin",
                                           "login_generation": j.old.generation, "new_generation": "fresh-ordinary",
                                           "operation_id": "fresh-ordinary", "expected_pin_revision": active["revision"],
                                           "expected_pin_digest": digest(active), "reason": "fresh", "_auth_context": AUTH})
            assert j.turns() == turns
            await j.store.submit(lambda c: (c.execute("DELETE FROM v2_spawn_admission_hold"), c.commit()))
            await check(j)
        finally:
            j.close()
    run(go())


def test_row17_foreign_open_cause_is_never_consumed_and_the_cell_is_not_owned(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            # Another writer's repin leaves an open split on the cell before the upgrade starts.
            from provider_cli_pin import digest
            active = await active_pin(j)
            j.faults["verify-artifact"] = stale_proof()
            await j.store.set_spawn_admission_hold("host-a", held_until=j.now + 100, reason="foreign")
            with pytest.raises(Exception):
                await j.runtime.operation({"action": "repin", "host": "host-a", "provider": j.provider, "account": "repin",
                                           "login_generation": j.old.generation, "new_generation": "foreign-gen",
                                           "operation_id": "foreign-op", "expected_pin_revision": active["revision"],
                                           "expected_pin_digest": digest(active), "reason": "foreign", "_auth_context": AUTH})
            await j.store.submit(lambda c: (c.execute("DELETE FROM v2_spawn_admission_hold"), c.commit()))
            j.faults.clear()
            before = await j.causes()
            assert [c[2] for c in before] == ["foreign-op"]  # an open foreign cause on the cell
            await j.start()
            await broken_point(j, "17")
            value = await j.record()
            assert value["cells"]["host-a:repin"]["state"] == "skipped", value["cells"]["host-a:repin"]
            assert await j.causes() == before, "foreign cause consumed"  # never consumed, never re-anchored
            assert (await j.central()).generation == j.old.generation and not (await j.record())["cells"]["host-a:repin"].get("used_generations")
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("at", ["before_dispatch", "after_host", "after_verify", "after_commit", "cancelled_after_host"])
def test_row18_interrupt_at_each_await_reopens_from_disk_and_resumes_from_durable_evidence(tmp_path, monkeypatch, at):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            if at == "before_dispatch":
                async def hook(name, detail):
                    if name == "repin":
                        j.effects.hook = None
                        raise Crash(at)
                j.effects.hook = hook
            elif at == "after_host":
                j.faults["repin"] = once(crash_after_host())
            elif at == "after_verify":
                async def verify(execute, account, action, op, generation, **kw):
                    j.faults.pop("verify-artifact")
                    await execute(account, action, op, generation, **kw)
                    raise Crash(at)
                j.faults["verify-artifact"] = verify
            elif at == "after_commit":
                async def hook(name, detail):
                    if name == "repin-returned":
                        j.effects.hook = None
                        raise Crash(at)
                j.effects.hook = hook
            else:
                async def cancel(execute, account, action, op, generation, **kw):
                    j.faults.pop("repin")
                    await execute(account, action, op, generation, **kw)
                    raise asyncio.CancelledError()
                j.faults["repin"] = cancel
            await j.start()
            await j.reopen()
            await broken_point(j, "18" + at)
            await check(j)
        finally:
            j.close()
    run(go())


def test_row18_recovery_replay_exception_is_not_swallowed_into_a_cleared_intent(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.faults["repin"] = once(crash_after_host())
            j.faults["verify-artifact"] = stale_proof()
            await j.start()
            await j.reopen()
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("code,kind", [("provider_cli_pin_mismatch", "hard"), ("account_repin_state_changed", "retry"),
                                       ("account_repin_lineage_invalid", "park")])
@pytest.mark.parametrize("effect", ["zero", "positive"])
def test_row19_error_class_is_applied_only_after_the_effect_is_settled(tmp_path, monkeypatch, code, kind, effect):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.faults["repin"] = once(after_host(code) if effect == "positive" else before_host(code))
            await j.start()
            await broken_point(j, "19" + effect + kind)
            value = await j.record()
            first = await first_attempt(j)
            status = (await j.attempt("repin", first))[0]
            branch = value["state"]
            if effect == "positive":
                assert status == "committed", ("policy branch: positive effect not settled", status)
            if kind == "hard":
                # Settled, then reverted: a successful replay cannot erase a substantive failure.
                assert branch == "rolled_back" and value.get("reason") == code, ("policy branch", branch, value.get("reason"))
                assert (await active_pin(j))["revision"] == 3 and value["operation_id"] + "-promote" not in await pin_history(j), "pin advanced"
            elif kind == "retry":
                assert branch == "done" and len(value["cells"]["host-a:repin"]["used_generations"]) >= 2, ("policy branch", branch)
            else:
                assert branch == "parked" and value["park_reason"] == code, ("policy branch", branch, value.get("park_reason"))
            await check(j)
        finally:
            j.close()
    run(go())


def test_row20_hold_replaced_after_services_stop_never_mutates_and_preserves_the_other_hold(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            fired = []

            async def hook(name, detail):
                if name == "services-stop" and not fired:
                    fired.append(len(j.effects.calls))
                    await j.store.submit(lambda c: (c.execute("UPDATE v2_spawn_admission_hold SET reason='other writer'"), c.commit()))
            j.effects.hook = hook
            await j.start()
            await broken_point(j, "20")
            assert fired, "the hold replacement never fired"
            after = [n for n, _ in j.effects.calls[fired[0]:]]
            assert not {"select", "restore", "repin"} & set(after), ("mutation under another writer's hold", after)
            assert await j.holds("other writer") == ["other writer"]  # never deleted
            assert j.turns() == 0
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("at", ["before_restore", "after_compensation_before_cleanup"])
def test_row21_interrupted_compensation_reopens_restarts_services_first_and_finishes(tmp_path, monkeypatch, at):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.effects.canary_fail = "upgrade_canary_failed"

            async def hook(name, detail):
                if at == "before_restore" and name == "restore":
                    j.effects.hook = None
                    raise Crash(at)
                if at != "before_restore" and name == "services-start" and any(n == "restore" for n, _ in j.effects.calls):
                    j.effects.hook = None
                    j.effects.services_up = False
                    raise Crash(at)
            j.effects.hook = hook
            await j.start()
            mark = j.mark = len(j.effects.calls)
            await j.reopen()
            await broken_point(j, "21" + at)
            after = [n for n, _ in j.effects.calls[mark:]]
            assert after and after[0] == "services-start", ("services restart first", after)
            await check(j)
            await converged_to_active(j)
        finally:
            j.close()
    run(go())


def test_row22_canary_failure_after_a_committed_repin_compensates_once_to_the_active_entry(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.effects.canary_fail = "upgrade_canary_failed"
            await j.start()
            await broken_point(j, "22")
            snap = await j.snapshot()
            assert snap["state"] == "rolled_back"
            await converged_to_active(j)
            await check(j)
        finally:
            j.close()
    run(go())


def test_row23_unproven_restore_parks_with_its_own_reason(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.effects.canary_fail = "upgrade_canary_failed"

            async def hook(name, detail):
                if name == "restore":
                    j.effects.journal.clear()  # the helper's journal is gone: restored=false
            j.effects.hook = hook
            await j.start()
            value = await j.record()
            assert value["state"] == "parked", value["state"]
            assert "release_restore_unproven" in (value["park_reason"], (value.get("park_detail") or {}).get("cause")), (
                value["park_reason"], value.get("park_detail"))
            await check(j)
        finally:
            j.close()
    run(go())


def test_row24_never_applied_forward_restores_config_without_a_reverse_turn(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            import provider_cli_artifact

            def refuse(*args, **kwargs):
                raise AccountError("provider_cli_pin_mismatch")
            monkeypatch.setattr(provider_cli_artifact, "verify", refuse)
            await j.start()
            await broken_point(j, "24")
            assert j.turns() == 0 and [n for n, _ in j.effects.calls].count("repin") == 1, "reverse turn for a never-applied forward"
            assert j.effects.config.get("repin") is None
            await check(j)
        finally:
            j.close()
    run(go())


def test_row25_committed_forward_then_canary_failure_reverses_with_a_distinct_tracked_request(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.effects.canary_fail = "upgrade_canary_failed"
            await j.start()
            await broken_point(j, "25")
            repins = [d["operation_id"] for n, d in j.effects.calls if n == "repin"]
            assert len(repins) == 2 and len(set(repins)) == 2, ("not exactly one distinct reverse request", repins)
            snap = await j.snapshot()
            assert set(snap["attempts"].values()) == {"committed"}
            await converged_to_active(j)
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("fault", ["proof_rejected", "reply_lost"])
def test_row26_failed_reverse_repin_parks_and_keeps_forward_history(tmp_path, monkeypatch, fault):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            j.effects.canary_fail = "upgrade_canary_failed"
            if fault == "proof_rejected":
                j.faults["verify-artifact"] = reverse_only(stale_proof())
            else:
                j.faults["repin"] = reverse_only(once(after_host("account_store_unavailable")))
            await j.start()
            await check(j)
        finally:
            j.close()
    run(go())


def test_row27_multi_cell_rollback_with_one_failed_reversal_issues_no_rollback_receipt(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch, aliases=("repin", "second"))
        try:
            seen = []
            j.faults["verify-artifact"] = reverse_only(stale_proof(seen=seen))
            await j.start()
            value = await j.record()
            # "repin" rolled forward, then the second cell's forward failed hard on its own host...
            second = value["cells"]["host-a:second"]
            assert (second.get("last_outcome") or {}).get("code") == "account_repin_execution_failed", second
            assert (await j.attempt("second", value["operation_id"] + "-" + second["used_generations"][0]))[0] != "committed"
            order = [(d["account"], d["operation_id"]) for n, d in j.effects.calls if n == "repin"]
            accounts = [a for a, _ in order]
            assert accounts[:2] == ["repin", "second"] and "repin" in accounts[2:], order
            # ...and the reverse of the prior cell is what hit R1.
            assert seen and seen[0] == ("repin", 3), seen
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("provider_changed", ["same", "other"])
def test_row28_active_pin_changes_while_an_attempt_is_open(tmp_path, monkeypatch, provider_changed):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            changed = []

            async def verify(execute, account, action, op, generation, **kw):
                result = await execute(account, action, op, generation, **kw)
                if not changed:
                    # An operator pin-set lands between the host effect and central verification.
                    active = await active_pin(j)
                    target = json.loads(json.dumps(active))
                    target["revision"] += 1
                    name = j.provider if provider_changed == "same" else ("claude" if j.provider == "codex" else "codex")
                    for artifact in target["providers"][name]["artifacts"].values():
                        artifact["resource_sha256"] = "f" * 64
                    await j.runtime.operation({"action": "pin-set", "pin": target, "expected_revision": active["revision"],
                                               "operation_id": "operator-pin-" + provider_changed, "reason": "operator",
                                               "_auth_context": AUTH})
                    changed.append(target["revision"])
                return {**result, "code_identity": "synthetic-stale-helper-identity"}
            j.faults["verify-artifact"] = verify
            await j.start()
            assert changed and (await active_pin(j))["revision"] == changed[0]
            value = await j.record()
            if provider_changed == "same":
                assert value["state"] == "parked" and value["park_reason"] in {"provider_entry_changed", UNRESOLVED}, value["state"]
            await check(j)
        finally:
            j.close()
    run(go())


def test_row29_catch_up_covers_a_noncandidate_repin_with_empty_candidates(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch, catch_up=True)
        try:
            j.faults["verify-artifact"] = stale_proof()
            await j.start()
            value = await j.record()
            assert value["mode"]["catch_up"] and not value["cells"]["host-a:repin"].get("candidate_generations")
            await check(j)
        finally:
            j.close()
    run(go())


def test_row30_abandon_is_refused_exactly_while_an_owned_attempt_is_unresolved(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            from provider_cli_upgrade import Step
            j.faults["verify-artifact"] = stale_proof()
            await j.start()
            value = await j.record()
            assert value["state"] == "parked", value["state"]
            first = await first_attempt(j)
            with pytest.raises(Step) as refused:
                await j.upgrades.abandon(j.provider, "operator ack", AUTH)
            assert refused.value.code == UNRESOLVED and refused.value.detail.get("attempt") == first
            assert await j.record() == value  # ownership retained, nothing touched
            assert (await j.attempt("repin", first))[0] == "open"
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("terminal", ["done", "rolled_back", "failed_before_mutation", "abandoned", "pin_write"])
def test_row31_every_terminal_write_and_promotion_refuses_a_hidden_owned_attempt(tmp_path, monkeypatch, terminal):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            from provider_cli_upgrade import Step
            # A rehearsal rolls one cell and stops: an open operation with no terminal receipt.
            await j.start(canary_only=True)
            value = await j.record()
            assert value["state"] == "rolling" and await j.receipt(value) is None
            # Hide an owned open attempt: a parked R1 record with no intent on the finished cell.
            await plant_open_attempt(j)
            hidden = (await j.record())["cells"]["host-a:repin"]["used_generations"][-1]
            revision, history = (await active_pin(j))["revision"], await pin_history(j)
            if terminal == "pin_write":
                await raw(j, lambda v: {**v, "state": "promoting", "mode": {**v["mode"], "canary_only": False}})
                await j.upgrades.promote(await j.record())
                after = await j.record()
                assert after["state"] == "parked" and after["park_reason"] == UNRESOLVED, (after["state"], after.get("park_reason"))
            else:
                if terminal == "abandoned":
                    await raw(j, lambda v: {**v, "state": "parked", "next_action": "x"})
                value = await j.record()
                with pytest.raises(Step) as refused:
                    if terminal == "abandoned":
                        await j.upgrades.abandon(j.provider, "ack", AUTH)
                    else:
                        await j.upgrades.transition(value, terminal)
                assert refused.value.code == UNRESOLVED
                assert refused.value.detail.get("attempt") == value["operation_id"] + "-" + hidden
                after = await j.record()
                assert after == value
            assert await j.receipt(after) is None
            assert (await active_pin(j))["revision"] == revision and await pin_history(j) == history
        finally:
            j.close()
    run(go())


def test_row32_lost_promotion_reply_is_read_back_without_a_second_revision(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            import provider_cli_initial
            real = provider_cli_initial.set_pair

            async def lost(runtime, message, **kw):
                await real(runtime, message, **kw)
                raise AccountError("provider_timeout")
            monkeypatch.setattr(provider_cli_initial, "set_pair", lost)
            await j.start()
            await broken_point(j, "32")
            value = await j.record()
            history = await pin_history(j)
            assert value["state"] == "done" and (await active_pin(j))["revision"] == 4 == value["pin_revision"], "second revision"
            assert [k for k in history if k == value["operation_id"] + "-promote"] == [value["operation_id"] + "-promote"]
            await check(j)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("notice", ["fails", "delivered"])
def test_row33_terminal_state_and_receipt_commit_together_and_notices_never_change_the_outcome(tmp_path, monkeypatch, notice):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            if notice == "fails":
                async def fail(stream, text, *, key):
                    raise RuntimeError("notice transport down")
                j.effects.notify = fail
            await j.start()
            await broken_point(j, "33" + notice)
            value = await j.record()
            receipt = await j.receipt(value)
            assert value["state"] == "done" and receipt and receipt[0] == "done" and json.loads(receipt[1]) == value, "terminal state and receipt apart"
            if notice == "delivered":
                done = [k for k, _ in j.effects.notices if k.startswith(value["operation_id"] + ":done:")]
                assert len(done) == 1 and len(set(k for k, _ in j.effects.notices)) == len(j.effects.notices)
            await check(j)
        finally:
            j.close()
    run(go())


# == exact ownership across prefix, host and provider ====================================================

def test_ownership_is_exact_across_same_id_other_account_other_host_and_other_provider_records(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            planted = []

            async def hook(name, detail):
                if name == "canary" and not planted:
                    # Open records carrying this operation's exact attempt id under another account, host
                    # or provider: well-formed copies of the committed record, none of them owned.
                    value = await j.record()
                    op = value["operation_id"] + "-" + value["cells"]["host-a:repin"]["used_generations"][0]
                    source = j.key("repin", op)

                    def plant(a):
                        data = json.loads(a.conn.execute("SELECT data FROM v2_account_recovery WHERE binding_key=?", (source,)).fetchone()[0])
                        for host, provider, account in (("host-a", j.provider, "primary"), ("host-b", j.provider, "repin"),
                                                        ("host-a", "claude", "repin")):
                            copy = {**data, "status": "parked", "park_reason": "provider_cli_pin_mismatch",
                                    "arguments": {**data["arguments"], "host": host, "provider": provider, "account": account}}
                            copy.pop("result", None)
                            key = "repin:" + ":".join((host, provider, account, op))
                            a.conn.execute("INSERT INTO v2_account_recovery VALUES (?,?,?)", (key, "parked", json.dumps(copy)))
                            planted.append(key)
                        a.conn.commit()
                    await j.runtime.run(plant)
            j.effects.hook = hook
            await j.start()
            value = await j.record()
            assert len(planted) == 3 and value["state"] == "done", (value["state"], value.get("park_reason"))
            rows = await j.store.submit(lambda c: [c.execute("SELECT state FROM v2_account_recovery WHERE binding_key=?", (k,)).fetchone()[0]
                                                   for k in planted])
            assert rows == ["parked"] * 3  # never consumed or settled by this operation
            await check(j)
        finally:
            j.close()
    run(go())


# == negative controls ===================================================================================
# Path-specific: each runs a passing row's own journey, replaces its correct outcome with the broken one
# the path table names, and requires that row's assertions to fail. They prove detection; they are not
# observed product failures.

async def _restore_elsewhere(j):
    j.effects.calls.append(("restore", {"op": "some-other-select-id"}))


async def _turn_on_first(j):
    await extra_turn(j)


async def _reopen_first(j):
    await reopen_record(j, await first_attempt(j))


async def _duplicate_turn(j):
    await extra_turn(j)
    await extra_turn(j)


async def _substitute_generation(j):
    await raw(j, lambda v: {**v, "cells": {k: ({**c, "generation": c["used_generations"][0]} if k == "host-a:repin" else c)
                                           for k, c in v["cells"].items()}})


async def _consume_foreign(j):
    await j.store.submit(lambda c: (c.execute("DELETE FROM v2_account_recovery WHERE binding_key LIKE 'repin:%:foreign-op'"), c.commit()))


async def _drop_receipt(j):
    await j.store.submit(lambda c: (c.execute("DELETE FROM v2_account_recovery WHERE binding_key LIKE 'provider-cli-upgrade:%'"), c.commit()))


async def _wrong_branch(j):
    await raw(j, lambda v: {**v, "state": "parked", "park_reason": "wrong_branch", "next_action": "x"})
    await _drop_receipt(j)


async def _mutate_under_foreign_hold(j):
    j.effects.calls.append(("select", {"op": "late"}))


async def _restore_before_services(j):
    j.effects.calls.insert(j.mark, ("restore", {"op": "before services"}))


async def _not_converged(j):
    central = j.central

    async def drifted(alias="repin"):
        return replace(await central(alias), version="9.9.9")
    j.central = drifted


async def _extra_reverse(j):
    j.effects.calls.append(("repin", {"operation_id": "second-reverse"}))


async def _second_revision(j):
    await raw(j, lambda v: {**v, "pin_revision": v["pin_revision"] + 1})


BROKEN = {
    # row: (test, params, broken outcome, the row's own assertion it must trip)
    "01": ("test_row01_crash_after_select_journal_reopens_and_restores_with_the_same_select_id", {}, _restore_elsewhere, "restore under another select id"),
    "02": ("test_row02_refusal_before_reservation_burns_the_id_and_settles_clean", {}, _turn_on_first, "never dispatched"),
    "03": ("test_row03_pending_reservation_then_crash_before_execute_reopens_and_settles", {"where": "execute"}, _duplicate_turn, "more than one native turn"),
    "04": ("test_row04_host_minimal_turn_failure_is_settled_not_left_as_an_unresolved_cause", {}, _reopen_first, "terminal with an unresolved owned repin"),
    "06": ("test_row06_stale_generation_at_the_host_is_a_zero_effect_refusal", {}, _duplicate_turn, "more than one native turn"),
    "08": ("test_row08_recovery_interrupted_during_inspection_reopens_and_resumes_once", {}, _duplicate_turn, "more than one native turn"),
    "12": ("test_row12_lost_upgrade_record_write_after_central_commit_reopens_and_adopts_once", {}, _duplicate_turn, "more than one native turn"),
    "14": ("test_row14_zero_effect_with_lost_settle_reply_stays_open_until_settled", {}, _duplicate_turn, "more than one native turn"),
    "15": ("test_row15_settled_zero_replay_returns_historical_and_never_substitutes_the_generation", {}, _substitute_generation, "substituted generation"),
    "17": ("test_row17_foreign_open_cause_is_never_consumed_and_the_cell_is_not_owned", {}, _consume_foreign, "foreign cause consumed"),
    "18before_dispatch": ("test_row18_interrupt_at_each_await_reopens_from_disk_and_resumes_from_durable_evidence", {"at": "before_dispatch"}, _duplicate_turn, "more than one native turn"),
    "18after_commit": ("test_row18_interrupt_at_each_await_reopens_from_disk_and_resumes_from_durable_evidence", {"at": "after_commit"}, _duplicate_turn, "more than one native turn"),
    "19zerohard": ("test_row19_error_class_is_applied_only_after_the_effect_is_settled", {"code": "provider_cli_pin_mismatch", "kind": "hard", "effect": "zero"}, _wrong_branch, "policy branch"),
    "19zeroretry": ("test_row19_error_class_is_applied_only_after_the_effect_is_settled", {"code": "account_repin_state_changed", "kind": "retry", "effect": "zero"}, _wrong_branch, "policy branch"),
    "19zeropark": ("test_row19_error_class_is_applied_only_after_the_effect_is_settled", {"code": "account_repin_lineage_invalid", "kind": "park", "effect": "zero"}, _wrong_branch, "policy branch"),
    "20": ("test_row20_hold_replaced_after_services_stop_never_mutates_and_preserves_the_other_hold", {}, _mutate_under_foreign_hold, "mutation under another writer's hold"),
    "21before_restore": ("test_row21_interrupted_compensation_reopens_restarts_services_first_and_finishes", {"at": "before_restore"}, _restore_before_services, "services restart first"),
    "21after_compensation_before_cleanup": ("test_row21_interrupted_compensation_reopens_restarts_services_first_and_finishes", {"at": "after_compensation_before_cleanup"}, _restore_before_services, "services restart first"),
    "22": ("test_row22_canary_failure_after_a_committed_repin_compensates_once_to_the_active_entry", {}, _not_converged, "not on the active version"),
    "24": ("test_row24_never_applied_forward_restores_config_without_a_reverse_turn", {}, _extra_reverse, "reverse turn for a never-applied forward"),
    "25": ("test_row25_committed_forward_then_canary_failure_reverses_with_a_distinct_tracked_request", {}, _extra_reverse, "distinct reverse request"),
    "32": ("test_row32_lost_promotion_reply_is_read_back_without_a_second_revision", {}, _second_revision, "second revision"),
    "33fails": ("test_row33_terminal_state_and_receipt_commit_together_and_notices_never_change_the_outcome", {"notice": "fails"}, _drop_receipt, "terminal state and receipt apart"),
    "33delivered": ("test_row33_terminal_state_and_receipt_commit_together_and_notices_never_change_the_outcome", {"notice": "delivered"}, _drop_receipt, "terminal state and receipt apart"),
}


@pytest.mark.parametrize("row", sorted(BROKEN))
def test_negative_control_row_assertions_reject_the_broken_outcome(tmp_path, monkeypatch, row):
    name, params, mutate, invariant = BROKEN[row]
    monkeypatch.setitem(BREAK, row, mutate)
    with pytest.raises(AssertionError, match=re.escape(invariant)):
        globals()[name](tmp_path, monkeypatch, **params)


# Generic oracle controls (N01-N14) on a clean journey the oracle accepts, and one positive control (P12).
MATCH = {"N01": "terminal with an unresolved owned repin", "N02": "host and central apart",
         "N03": "candidate without a central commit", "N04": "more than one native turn",
         "N05": "terminal receipt on an open operation", "N06": "owned hold left behind", "N07": "services left down",
         "N08": "park without a usable cause", "N09": "park without a usable cause", "N10": "open repin not tracked",
         "N11": "unresolved owned repin", "N13": "open repin not tracked", "N14": "without exactly one open owned attempt"}
GENERIC = ["N01_terminal_with_open_owned_attempt", "N02_host_and_central_apart_at_terminal",
           "N03_candidate_without_central_commit", "N04_second_native_turn_for_one_attempt",
           "N05_terminal_receipt_on_open_operation", "N06_owned_hold_left_behind", "N07_services_left_down",
           "N08_park_without_next_action", "N09_park_reason_hidden_by_type_error",
           "N10_open_attempt_untracked_while_parked", "N11_rollback_receipt_with_open_attempt_on_second_cell",
           "N13_open_attempt_tracked_by_an_unrelated_intent", "N14_two_open_attempts_one_tracked",
           "P12_positive_tracked_open_attempt_on_parked_operation_is_accepted"]


@pytest.mark.parametrize("name", GENERIC)
def test_oracle_control(tmp_path, monkeypatch, name):
    async def go():
        two = name.startswith("N11")
        j = await Journey.open(tmp_path, monkeypatch, aliases=("repin", "second") if two else ("repin",))
        try:
            await j.start()
            assert (await j.record())["state"] == ("rolled_back" if two else "done")
            await check(j)  # the unbroken journey is accepted

            async def to_parked():
                await raw(j, lambda v: {**v, "state": "parked", "next_action": "settle the repin, then rerun"})
                await _drop_receipt(j)
            if name.startswith("N01"):
                await plant_open_attempt(j)
            elif name.startswith("N02"):
                j.host_generation = lambda alias="repin": "moved-on-host"
            elif name.startswith("N03"):
                await raw(j, lambda v: {**v, "cells": {k: ({**c, "used_generations": c["used_generations"][1:] + ["ghost-1"]} if k == "host-a:repin" else c)
                                                       for k, c in v["cells"].items()}})
            elif name.startswith("N04"):
                await extra_turn(j)
            elif name.startswith("N05"):
                await raw(j, lambda v: {**v, "state": "rolling"})
            elif name.startswith("N06"):
                op = (await j.record())["operation_id"]
                await j.store.set_spawn_admission_hold("host-a", held_until=j.now + 100, reason="provider upgrade " + op)
            elif name.startswith("N07"):
                j.effects.services_up = False
            elif name.startswith("N08"):
                await raw(j, lambda v: {**v, "state": "parked", "next_action": None})
                await _drop_receipt(j)
            elif name.startswith("N09"):
                await raw(j, lambda v: {**v, "state": "parked", "next_action": "x",
                                        "park_reason": "Upgrades.park() got multiple values for keyword argument 'cell'"})
                await _drop_receipt(j)
            elif name.startswith("N10"):
                await plant_open_attempt(j)
                await to_parked()
            elif name.startswith("N11"):
                # Plant an open owned attempt on the second cell (whose forward was settled zero).
                value = await j.record()
                op = value["operation_id"]
                second = value["cells"]["host-a:second"]
                burned = second["used_generations"][0]
                ghost = burned[:-1] + "9"

                def plant(a):
                    data = json.loads(a.conn.execute("SELECT data FROM v2_account_recovery WHERE binding_key=?",
                                                     (j.key("second", op + "-" + burned),)).fetchone()[0])
                    data["arguments"] = {**data["arguments"], "new_generation": ghost, "operation_id": op + "-" + ghost}
                    data.update(status="parked", park_reason="provider_cli_pin_mismatch")
                    a.conn.execute("INSERT INTO v2_account_recovery VALUES (?,?,?)", (j.key("second", op + "-" + ghost), "parked", json.dumps(data)))
                    a.conn.commit()
                await j.runtime.run(plant)
                await raw(j, lambda v: {**v, "cells": {**v["cells"], "host-a:second": {**v["cells"]["host-a:second"],
                          "used_generations": v["cells"]["host-a:second"]["used_generations"] + [ghost]}}})
            elif name.startswith("N13"):
                await plant_open_attempt(j)
                await to_parked()
                await raw(j, lambda v: {**v, "cells": {k: ({**c, "repin_intent": {**(c.get("repin_intent") or {}), "operation_id": "unrelated"}}
                                                           if k == "host-a:repin" else c) for k, c in v["cells"].items()}})
                j.host_generation = lambda alias="repin": "split-on-host"
            elif name.startswith("N14"):
                await plant_open_attempt(j, track=True)
                value = await j.record()
                generation = value["cells"]["host-a:repin"]["used_generations"][-1]
                op = value["operation_id"]
                other = generation[:-1] + "8"

                def second_ghost(a):
                    data = json.loads(a.conn.execute("SELECT data FROM v2_account_recovery WHERE binding_key=?",
                                                     (j.key("repin", op + "-" + generation),)).fetchone()[0])
                    data["arguments"] = {**data["arguments"], "new_generation": other, "operation_id": op + "-" + other}
                    a.conn.execute("INSERT INTO v2_account_recovery VALUES (?,?,?)", (j.key("repin", op + "-" + other), "parked", json.dumps(data)))
                    a.conn.commit()
                await j.runtime.run(second_ghost)
                await raw(j, lambda v: {**v, "cells": {k: ({**c, "used_generations": c["used_generations"] + [other]} if k == "host-a:repin" else c)
                                                       for k, c in v["cells"].items()}})
                await to_parked()
                j.host_generation = lambda alias="repin": "split-on-host"
            else:  # P12: positive control, a correctly tracked open attempt on a parked operation
                await plant_open_attempt(j, track=True)
                await to_parked()
                j.host_generation = lambda alias="repin": "split-on-host"
                await check(j)
                return
            with pytest.raises(AssertionError, match=re.escape(MATCH[name[:3]])):
                await check(j)
        finally:
            j.close()
    run(go())
