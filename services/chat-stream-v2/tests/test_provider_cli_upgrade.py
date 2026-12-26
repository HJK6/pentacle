"""One fleet CLI upgrade operation, driven against an in-memory fleet of host effects."""
import asyncio
from dataclasses import replace
import json

import pytest

from provider_accounts import AccountError
from provider_cli_fixtures import release_pair
from provider_cli_upgrade import Step, Upgrades, effective, record
from test_account_rotation import NOW, binding
from test_account_runtime import AUTH, setup

HOSTS = ("host-a", "host-b")
OPERATOR = {"operator_authenticated": True}
NEW = {"codex": "0.161.0", "claude": "2.1.400"}


def artifacts(provider, version, *, salt=""):
    return {p: {"provenance": f"https://releases.example.test/{provider}/{version}",
                "native_sha256": (provider[0] + version.replace(".", "") + salt + "c" * 64)[:64].replace(".", "c"),
                "resource_sha256": "d" * 64} for p in ("darwin-arm64", "linux-x64")}


def hexed(value):
    return "".join(c if c in "0123456789abcdef" else "e" for c in value)


class Fleet:
    """Host config, services, seats and repins as the operation observes them."""

    def __init__(self, runtime, clock):
        self.runtime, self.clock = runtime, clock
        self.config = {}
        self.journal = {}
        self.services_up = {h: True for h in HOSTS}
        self.service_log = []
        self.seat_map = {}
        self.inflight = {}
        self.online = {h: True for h in HOSTS}
        self.stage_salt = {}
        self.fail = {}
        self.calls = []
        self.notices = []
        self.seat_generation = {}
        self.closed = []
        self.canaries = []
        self.hook = None

    def hosts(self):
        return dict(self.online)

    def platform(self, host):
        return "darwin-arm64"

    async def step(self, name, **detail):
        self.calls.append((name, detail))
        if self.hook is not None:
            await self.hook(name, detail)
        failure = self.fail.get(name)
        if callable(failure):
            failure = failure(detail)
        if failure:
            raise Step(failure)

    async def stage(self, host, provider, version, platform, op):
        await self.step("stage", host=host, platform=platform)
        value = {p: {k: hexed(v) if k != "provenance" else v for k, v in a.items()}
                 for p, a in artifacts(provider, version, salt=self.stage_salt.get(host, "")).items()}
        return {"outcome": "ok", "provider": provider, "version": version, "platform": platform,
                "artifact": value[platform], "executable": f"/releases/{provider}/{version}/{platform}/{provider}",
                "resource_root": f"/releases/{provider}/{version}/{platform}"}

    async def select(self, host, provider, alias, op, release=None, restore=False):
        # Keyed by operation id like provider_cli_release_host.select: the journal (preimage and
        # target) is saved before the config changes, and a restore finds it by the same id only.
        await self.step("restore" if restore else "select", host=host, account=alias, op=op)
        key = (host, provider, alias)
        prior = self.journal.get(op)
        if restore:
            if prior is None:
                return {"outcome": "ok", "restored": False}
            if prior["preimage"] is None:
                self.config.pop(key, None)
            else:
                self.config[key] = prior["preimage"]
            self.journal[op] = {**prior, "state": "restored"}
            return {"outcome": "ok", "restored": True}
        if prior is not None and prior["state"] == "selected" and self.config.get(key) != release:
            raise AccountError("release_select_conflict")
        self.journal[op] = {"preimage": prior["preimage"] if prior else self.config.get(key),
                            "target": release, "state": "selected"}
        self.config[key] = release
        return {"outcome": "ok"}

    async def services(self, host, provider, op, *, stop):
        await self.step("services-stop" if stop else "services-start", host=host)
        self.services_up[host] = not stop
        self.service_log.append(("stop" if stop else "start", host))
        return {"outcome": "ok"}

    async def repin(self, message, authority):
        # Like the real repin, every dispatched attempt leaves its own durable record: done on success,
        # open after an uncertain transport failure; a refusal before dispatch leaves none.
        await authority({})
        try:
            result = await self._repin(message)
        except AccountError as exc:
            from provider_cli_upgrade import UNCERTAIN_REPIN
            if str(exc) in UNCERTAIN_REPIN:
                await self._record(message, "parked", park_reason=str(exc))
            raise
        await self._record(message, "done", result=result)
        return result

    async def _record(self, message, status, **extra):
        from account_repin import _key, _payload
        value = _payload(message)
        data = json.dumps({"arguments": value, "status": status, **extra})
        await self.runtime.run(lambda a: (a.conn.execute("INSERT OR REPLACE INTO v2_account_recovery VALUES (?,?,?)",
                                                         (_key(value), status, data)), a.conn.commit()))

    async def _repin(self, message):
        await self.step("repin", host=message["host"], account=message["account"], generation=message["new_generation"])
        from account_repin import target_pin
        pin = await self.runtime.run(lambda a: target_pin(a, message))
        entry = pin["providers"][message["provider"]]
        old = await self.runtime.run(lambda a: a._available(a._cell(message["host"], message["provider"], message["account"])))
        if old.generation == message["new_generation"]:
            return {"outcome": "repinned", "binding": old.public()}
        selected = self.config.get((message["host"], message["provider"], message["account"]))
        native = selected["artifact"]["native_sha256"] if selected else release_pair()["providers"][message["provider"]]["artifacts"]["darwin-arm64"]["native_sha256"]
        if native != entry["artifacts"]["darwin-arm64"]["native_sha256"]:
            raise AccountError("provider_cli_pin_mismatch")
        new = replace(old, generation=message["new_generation"], home=old.home.rsplit("/", 1)[0] + "/" + message["new_generation"],
                      version=entry["version"] if message["provider"] == "codex" else entry["version"] + " (Claude Code)",
                      executable_sha256=native)
        await self.runtime.run(lambda a: a.register(new))
        return {"outcome": "repinned", "binding": new.public()}

    async def seats(self, host, provider, alias):
        return list(self.seat_map.get((host, provider, alias), []))

    async def in_flight(self, host, provider):
        return self.inflight.get((host, provider), 0)

    async def unmanaged(self, host, provider, alias):
        return [{"pid": 4242, "path": "/opt/unknown/codex"}]

    async def canary(self, value, request, on_seat=None):
        if on_seat is not None:
            await on_seat("seat-" + request["session_name"])
        await self.step("canary", host=request["host"], account=request["account"], session_name=request["session_name"])
        from provider_cli_pin import check
        from provider_cli_upgrade import canary_admits, wire_fields
        sealed = {k: v for k, v in request.items() if k != "_marker"}
        message = {**sealed, "_provider_cli_upgrade_canary": value["operation_id"]}
        admitted = await self.runtime.run(lambda a: canary_admits(a.conn, message, self.clock(), host=request["host"],
                                                                  session_name=request["session_name"]))
        assert admitted is not None and wire_fields(message) == value["canary"]["request"]
        bound = await self.runtime.run(lambda a: a._available(a._cell(request["host"], request["provider"], request["account"])))
        pin = await self.runtime.run(lambda a: check(a, bound))
        self.canaries.append((request["host"], request["account"], bound.generation))
        return {"binding": bound.public(), "admission": {"artifact": {"artifact": pin["providers"][bound.provider]["artifacts"]["darwin-arm64"]}}}

    async def close_canary(self, provider, canary):
        """Close the named seat only if it is still the canary's own binding."""
        key = (canary["host"], provider, canary["account"])
        name = canary["session_name"]
        if name not in self.seat_map.get(key, []) or self.seat_generation.get(name) != canary.get("seat_generation"):
            return False
        self.seat_map[key] = [s for s in self.seat_map[key] if s != name]
        self.closed.append(name)
        return True

    async def notify(self, stream, text, *, key):
        self.notices.append((stream, text))


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds
        await asyncio.sleep(0)


async def fleet(providers=("codex",), *, accounts=("primary", "spare")):
    store, runtime = await setup()
    clock = Clock()
    runtime.clock = clock
    for host in HOSTS:
        for provider in providers:
            for alias in accounts:
                account = replace(binding(alias, host, provider), home=f"/private-fixture/{host}/{provider}/{alias}/login-one")
                if await runtime.run(lambda a, k=account.key: a.bound(k)) is None:
                    await runtime.run(lambda a, b=account: a.register(b))
            await runtime.run(lambda a, h=host, p=provider: a.set_default(host=h, provider=p, alias="primary"))
    def current(a):
        a.conn.execute("INSERT OR REPLACE INTO kv VALUES ('event_push.target_sha','sha')")
        a.conn.execute("INSERT OR REPLACE INTO kv VALUES ('event_push.runtime.host-b',?)",
                       (json.dumps({"sha": "sha", "admitted": True, "incarnation": "i", "pid": 1, "observed_at_epoch": NOW}),))
        a.conn.commit()
    await runtime.run(current)
    effects = Fleet(runtime, clock)
    upgrades = Upgrades(runtime, effects, sleep=clock.sleep, clock=clock)
    runtime._upgrades = upgrades
    return store, runtime, upgrades, effects


async def settle(upgrades, provider="codex"):
    task = upgrades.tasks.get(provider)
    if task is not None:
        await asyncio.wait_for(task, timeout=30)
    return await upgrades.load(provider)


async def pin(runtime):
    from provider_cli_pin import current
    return await runtime.run(current)


async def holds(store):
    return await store.submit(lambda c: c.execute("SELECT count(*) FROM v2_spawn_admission_hold").fetchone()[0])


async def generations(runtime, provider="codex"):
    return {(b.host, b.alias): b for b in await runtime.run(lambda a: [a._available(a._cell(h, provider, al))
            for h in HOSTS for al in ("primary", "spare")])}


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_happy_path_promotes_once_with_every_cell_on_the_candidate(provider):
    async def run():
        store, runtime, upgrades, effects = await fleet((provider,))
        try:
            before = await pin(runtime)
            started = await upgrades.start({"provider": provider, "version": NEW[provider]}, AUTH)
            value = await settle(upgrades, provider)
            assert value["state"] == "done", value.get("park_reason")
            after = await pin(runtime)
            assert after["revision"] == before["revision"] + 1
            assert after["providers"][provider]["version"] == NEW[provider]
            other = "claude" if provider == "codex" else "codex"
            assert after["providers"][other] == before["providers"][other]
            from provider_cli_pin import check
            for bound in (await generations(runtime, provider)).values():
                assert (await runtime.run(lambda a, b=bound: check(a, b)))["revision"] == after["revision"]
            assert await holds(store) == 0 and all(effects.services_up.values())
            assert len(effects.canaries) == 4
            # The canary cell is a non-default account, rolled alone first.
            assert value["order"][0].endswith(":spare")
            assert started["operation_id"].startswith(f"pcu-{provider}-")
            receipt = await runtime.run(lambda a: a.conn.execute("SELECT state FROM v2_account_recovery WHERE binding_key=?",
                                                                 ("provider-cli-upgrade:" + value["operation_id"],)).fetchone())
            assert receipt[0] == "done"
        finally:
            store.stop()
    asyncio.run(run())


def test_open_seat_without_allow_waiting_changes_nothing_and_names_the_seats():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.seat_map[("host-b", "codex", "primary")] = ["host-b:worker"]
            result = await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            assert result["state"] == "drain_required" and result["seats"] == {"host-b:primary": ["host-b:worker"]}
            assert await upgrades.load("codex") is None and effects.calls == []
        finally:
            store.stop()
    asyncio.run(run())


def test_hash_disagreement_between_hosts_ends_before_any_hold_config_or_pin_change():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.stage_salt["host-b"] = "1"
            before = await pin(runtime)
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "failed_before_mutation" and value["reason"] == "release_hash_disagreement"
            assert await holds(store) == 0 and not effects.config and await pin(runtime) == before
            assert not any(name in {"select", "repin", "services-stop"} for name, _ in effects.calls)
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("failing", [1, 2], ids=["first-cell", "second-cell"])
def test_canary_failure_reverts_every_rolled_cell_and_keeps_the_pin(failing):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            count = [0]
            def canary(detail):
                count[0] += 1
                return "upgrade_canary_failed" if count[0] == failing else None
            effects.fail["canary"] = canary
            before = await pin(runtime)
            original = await generations(runtime)
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "rolled_back"
            assert await pin(runtime) == before and await holds(store) == 0
            assert all(effects.services_up.values()) and not effects.config  # host config preimages restored
            from provider_cli_pin import check
            for key, bound in (await generations(runtime)).items():
                assert (await runtime.run(lambda a, b=bound: check(a, b)))["revision"] == before["revision"]
                if bound.generation != original[key].generation:
                    assert bound.version == original[key].version  # rolled back under a fresh generation
            assert effects.notices and "rolled_back" in effects.notices[-1][1]
            # The same command again succeeds with freshly generated ids.
            effects.fail.clear()
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            again = await settle(upgrades)
            assert again["state"] == "done" and again["operation_id"] != value["operation_id"]
        finally:
            store.stop()
    asyncio.run(run())


def test_every_restore_uses_the_journal_id_its_select_recorded_before_dispatch():
    """The revert after a committed repin restores host config under the select's own id."""
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.fail["canary"] = "upgrade_canary_failed"
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "rolled_back" and not effects.config
            selects = [d["op"] for name, d in effects.calls if name == "select"]
            restores = [d["op"] for name, d in effects.calls if name == "restore"]
            assert selects and set(restores) == set(selects)  # no restore under an id nothing selected
            assert all(j["state"] == "restored" for j in effects.journal.values())
            assert all(not c.get("release_select") for c in value["cells"].values())
        finally:
            store.stop()
    asyncio.run(run())


def test_a_confirmed_select_without_restore_proof_parks_instead_of_rolling_back():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.fail["canary"] = "upgrade_canary_failed"
            async def lose_journal(name, detail):
                if name == "restore":
                    effects.journal.pop(detail["op"], None)
            effects.hook = lose_journal
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "parked", value
            assert "release_restore_unproven" in json.dumps(value)
            assert effects.config  # config was not silently left as "restored"
        finally:
            store.stop()
    asyncio.run(run())


def test_an_uncertain_select_reverts_without_proof_and_its_retry_reuses_the_same_journal_id():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            # The first select dies before the helper journals, so config never changed.
            effects.fail["select"] = lambda d: "provider_timeout" if not any(n == "select" for n, _ in effects.calls[:-1]) else None
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "done", value
            selects = [d["op"] for name, d in effects.calls if name == "select"]
            restores = [d["op"] for name, d in effects.calls if name == "restore"]
            assert restores == [selects[0]]  # the uncertain select was restored under its own id
            assert selects[1] == selects[0] and effects.journal[selects[0]]["state"] == "selected"
            # A repeated restore of a journaled select is idempotent and still proves the restore.
            first = await effects.select("host-a", "codex", "primary", selects[1], restore=True)
            again = await effects.select("host-a", "codex", "primary", selects[1], restore=True)
            assert first["restored"] and again["restored"]
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("cause", ["upgrade_host_held", "account_repin_home_busy", "upgrade_launch_in_flight"])
def test_retry_outcomes_retry_then_park_with_the_candidate_accepted(cause):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            if cause == "upgrade_host_held":
                await store.set_spawn_admission_hold("host-a", held_until=NOW + 100000, reason="deploy")
            elif cause == "upgrade_launch_in_flight":
                effects.inflight[("host-a", "codex")] = 1
            else:
                effects.fail["repin"] = lambda d: "account_repin_home_busy" if d["host"] == "host-a" else None
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "parked" and value["park_reason"] == cause
            if cause == "account_repin_home_busy":
                assert value["park_detail"]["unmanaged"] == [{"pid": 4242, "path": "/opt/unknown/codex"}]
            assert value["candidate"] is not None and value["candidate_kept"]
            assert await holds(store) == (1 if cause == "upgrade_host_held" else 0)
            assert all(effects.services_up.values())
        finally:
            store.stop()
    asyncio.run(run())


def test_a_seat_appearing_between_the_empty_check_and_the_hold_retries_and_then_waits():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            calls = [0]
            async def hook(name, detail):
                if name == "stage":
                    return
            original = upgrades.take_hold
            async def take_hold(value, host):
                row = await original(value, host)
                calls[0] += 1
                if calls[0] == 1:
                    effects.seat_map[(host, "codex", value["cells"][value["order"][0]]["account"])] = ["late:seat"]
                return row
            upgrades.take_hold = take_hold
            await upgrades.start({"provider": "codex", "version": NEW["codex"], "allow_waiting": True}, AUTH)
            for _ in range(200):
                await asyncio.sleep(0)
                value = await upgrades.load("codex")
                if value["cells"][value["order"][0]]["state"] == "waiting_for_drain" if value.get("order") else False:
                    break
            effects.seat_map.clear()
            value = await settle(upgrades)
            assert value["state"] == "done"
            assert await holds(store) == 0
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("queue", ["works", "fails"])
def test_parked_and_terminal_states_durably_notify_the_commissioner_once(queue):
    """The real Effects.notify persists one outbound notice per transition; a queue failure never touches state."""
    async def run():
        from provider_cli_upgrade import Effects
        store, runtime, upgrades, effects = await fleet()
        try:
            real = Effects(runtime)
            sent = []
            async def notify(stream, text, *, key):
                sent.append(key)
                await real.notify(stream, text, key=key)
                await real.notify(stream, text, key=key)  # a repeated delivery attempt for the same transition
            effects.notify = notify
            if queue == "fails":
                async def broken(**_):
                    raise RuntimeError("outbound queue unavailable")
                store.enqueue_outbound_notice = broken
            hits = [0]
            def failing(detail):
                hits[0] += 1
                return "maintenance_service_busy" if hits[0] == 2 else None
            effects.fail["services-stop"] = failing
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "parked" and value["park_reason"] == "maintenance_service_busy"
            await upgrades.cancel("codex", AUTH)
            value = await settle(upgrades)
            assert value["state"] == "rolled_back"
            rows = await store.submit(lambda c: [dict(r) for r in c.execute(
                "SELECT recipient_stream_id, kind, body FROM v2_outbound_notices WHERE kind='provider_upgrade'")])
            if queue == "fails":
                assert rows == [] and len(sent) == 2
            else:
                assert [r["recipient_stream_id"] for r in rows] == [AUTH["stream_id"]] * 2
                assert "parked" in rows[0]["body"] and "rolled_back" in rows[1]["body"]
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["refused", "uncertain"])
def test_a_candidate_repin_that_never_committed_is_not_rolled_back_but_an_uncertain_one_is_kept(outcome):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            cause = "account_repin_lineage_invalid" if outcome == "refused" else "provider_timeout"
            effects.fail["repin"] = lambda d: cause if d["host"] == "host-a" and d["account"] == "primary" else None
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "parked", value.get("park_reason")
            cell = next(c for c in value["cells"].values() if (c["host"], c["account"]) == ("host-a", "primary"))
            used = cell["used_generations"]
            assert len(set(used)) == len(used)  # a burned id is never dispatched twice
            bound = (await generations(runtime))[("host-a", "primary")].generation
            assert bound not in used  # nothing committed
            if outcome == "refused":
                assert cell["candidate_generations"] == [] and not cell.get("repin_intent")
            else:
                assert set(cell["candidate_generations"]) == set(used)  # kept for reconciliation
            effects.fail.clear()
            before = len(effects.calls)
            await upgrades.cancel("codex", AUTH)
            value = await settle(upgrades)
            assert value["state"] == "rolled_back"
            touched = [(n, d) for n, d in effects.calls[before:] if d.get("host") == "host-a" and d.get("account") == "primary"]
            if outcome == "refused":
                assert touched == []  # no hold, services stop or repin for a cell that never changed
            else:
                assert any(n == "repin" for n, _ in touched)
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("cause", ["maintenance_service_busy", "account_repin_lineage_invalid"])
def test_park_then_resume_cancel_or_abandon(cause):
    async def run():
        for exit_ in ("resume", "cancel", "abandon"):
            store, runtime, upgrades, effects = await fleet()
            try:
                hits = [0]
                def failing(detail):
                    hits[0] += 1
                    return cause if hits[0] == 2 else None
                effects.fail["services-stop" if cause == "maintenance_service_busy" else "repin"] = failing
                before = await pin(runtime)
                await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
                value = await settle(upgrades)
                assert value["state"] == "parked" and value["park_reason"] == cause and value["next_action"]
                assert await holds(store) == 0 and all(effects.services_up.values())
                # The candidate stays accepted for the cell already rolled.
                rolled = [k for k, c in value["cells"].items() if c["state"] == "rolled"]
                assert rolled
                from provider_cli_pin import check
                host, alias = rolled[0].split(":")
                bound = (await generations(runtime))[(host, alias)]
                assert (await runtime.run(lambda a: check(a, bound)))["revision"] == before["revision"] + 1
                effects.fail.clear()
                if exit_ == "resume":
                    await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
                    assert (await settle(upgrades))["state"] == "done"
                elif exit_ == "cancel":
                    await upgrades.cancel("codex", AUTH)
                    final = await settle(upgrades)
                    assert final["state"] == "rolled_back" and await pin(runtime) == before
                else:
                    with pytest.raises(AccountError, match="provider_upgrade_ack_required"):
                        await upgrades.abandon("codex", " ", AUTH)
                    final = await upgrades.abandon("codex", "operator accepted the split", AUTH)
                    assert final["state"] == "abandoned" and final["left_off_active_pin"] == rolled
                    assert await pin(runtime) == before and await holds(store) == 0
            finally:
                store.stop()
    asyncio.run(run())


def test_allow_waiting_rolls_other_cells_and_the_waiting_cell_once_its_home_empties():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.seat_map[("host-a", "codex", "primary")] = ["host-a:busy"]
            await upgrades.start({"provider": "codex", "version": NEW["codex"], "allow_waiting": True}, AUTH)
            for _ in range(500):
                await asyncio.sleep(0)
                value = await upgrades.load("codex")
                if (sum(1 for c in value["cells"].values() if c["state"] == "rolled") == 3
                        and value["cells"]["host-a:primary"]["state"] == "waiting_for_drain"):
                    break
            value = await upgrades.load("codex")
            assert value["cells"]["host-a:primary"]["state"] == "waiting_for_drain"
            assert value["cells"]["host-a:primary"]["seats"] == ["host-a:busy"]
            effects.seat_map.clear()
            assert (await settle(upgrades))["state"] == "done"
        finally:
            store.stop()
    asyncio.run(run())


def test_manual_pin_set_during_an_open_operation_parks_it_and_the_active_pin_governs():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            async def hook(name, detail):
                if name == "canary" and len(effects.canaries) == 1:
                    manual = dict(release_pair(), revision=2)
                    manual["providers"]["codex"]["version"] = "0.162.0"
                    await runtime.operation({"action": "pin-set", "pin": manual, "expected_revision": 1,
                                             "operation_id": "manual", "reason": "fixture", "_auth_context": AUTH})
            effects.hook = hook
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "parked" and value["park_reason"] == "provider_entry_changed"
            assert value["candidate_kept"] is False
            assert await runtime.run(lambda a: effective(a.conn, "codex", __import__("provider_cli_pin").current(a))) is None
        finally:
            store.stop()
    asyncio.run(run())


def test_codex_and_claude_operations_run_together_and_promote_independently():
    async def run():
        store, runtime, upgrades, effects = await fleet(("codex", "claude"))
        try:
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            await upgrades.start({"provider": "claude", "version": NEW["claude"]}, AUTH)
            codex = await settle(upgrades, "codex")
            claude = await settle(upgrades, "claude")
            assert codex["state"] == "done" and claude["state"] == "done", (codex.get("park_reason"), claude.get("park_reason"))
            final = await pin(runtime)
            assert final["revision"] == 3
            assert final["providers"]["codex"]["version"] == NEW["codex"]
            assert final["providers"]["claude"]["version"] == NEW["claude"]
            assert await holds(store) == 0
        finally:
            store.stop()
    asyncio.run(run())


def test_offline_cell_is_skipped_and_a_later_run_catches_it_up():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.online["host-b"] = False
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "done"
            assert {k: c["reason"] for k, c in value["cells"].items() if c["state"] == "skipped"} == \
                {"host-b:primary": "offline", "host-b:spare": "offline"}
            effects.online["host-b"] = True
            caught = await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            assert caught["mode"]["catch_up"] is True
            final = await settle(upgrades)
            assert final["state"] == "done" and final.get("pin_revision") is None
            assert {k for k, c in final["cells"].items() if c["state"] == "rolled"} == {"host-b:primary", "host-b:spare"}
            from provider_cli_pin import check
            for bound in (await generations(runtime)).values():
                assert (await runtime.run(lambda a, b=bound: check(a, b)))["providers"]["codex"]["version"] == NEW["codex"]
        finally:
            store.stop()
    asyncio.run(run())


STEPS = ("services-stop", "select", "repin", "canary")


class Crash(BaseException):
    """The daemon process dies: no further effect, cleanup or record write happens."""


@pytest.mark.parametrize("step", STEPS)
def test_daemon_restart_during_a_cell_roll_continues_with_services_up_and_no_hold(step):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            async def noop(*args, **kwargs):
                return await upgrades.load("codex")
            async def hook(name, detail):
                if effects.crashed:
                    raise Crash()
                if name == step and not effects.fired:
                    effects.fired = effects.crashed = True
                    for method in ("drop_hold", "write", "set_cell", "start_services", "revert"):
                        setattr(upgrades, method, noop)
                    raise Crash()
            effects.crashed = effects.fired = False
            effects.hook = hook
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            with pytest.raises(Crash):
                await asyncio.wait_for(upgrades.tasks["codex"], timeout=30)
            effects.crashed = False
            effects.hook = None
            restarted = Upgrades(runtime, effects, sleep=upgrades.sleep, clock=upgrades.clock)
            await restarted.resume()
            value = await settle(restarted)
            assert value["state"] == "done", (value.get("park_reason"), value.get("park_detail"))
            assert await holds(store) == 0 and all(effects.services_up.values())
            assert sorted(effects.config) == sorted((h, "codex", a) for h in HOSTS for a in ("primary", "spare"))
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("other", ["none", "unrelated-seat", "reused-name"])
def test_restart_mid_canary_closes_only_its_own_canary_and_proves_the_home_empty_before_revert(other):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            async def noop(*args, **kwargs):
                return await upgrades.load("codex")
            async def hook(name, detail):
                if effects.crashed:
                    raise Crash()
                if name == "canary" and not effects.fired:
                    effects.fired = effects.crashed = True
                    record = (await upgrades.load("codex"))["canary"]
                    home = (detail["host"], "codex", detail["account"])
                    seat = detail["session_name"]
                    effects.seat_map[home] = [seat]
                    # The canary's own seat generation, or a same-login seat that reused its name.
                    effects.seat_generation[seat] = record["seat_generation"] if other != "reused-name" else "reused-seat"
                    if other == "unrelated-seat":
                        effects.seat_map[home].append("operator-seat")
                    effects.home = home
                    for method in ("drop_hold", "write", "set_cell", "start_services", "revert"):
                        setattr(upgrades, method, noop)
                    raise Crash()
            effects.crashed = effects.fired = False
            effects.hook = hook
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            with pytest.raises(Crash):
                await asyncio.wait_for(upgrades.tasks["codex"], timeout=30)
            effects.crashed = False
            effects.hook = None
            waits = [0]
            async def sleep(seconds):
                waits[0] += 1
                if waits[0] == 3:  # the operator closes the seat the operation does not own
                    effects.seat_map[effects.home] = [s for s in effects.seat_map[effects.home] if s not in effects.foreign]
                await upgrades.sleep(seconds)
            effects.foreign = {"operator-seat"} | ({effects.seat_map[effects.home][0]} if other == "reused-name" else set())
            restarted = Upgrades(runtime, effects, sleep=sleep, clock=upgrades.clock)
            reverts = []
            real_revert = restarted.revert
            async def watched_revert(value, key, hold):
                reverts.append((list(effects.seat_map.get(effects.home, [])), await holds(store)))
                return await real_revert(value, key, hold)
            restarted.revert = watched_revert
            await restarted.resume()
            value = await settle(restarted)
            assert value["state"] == "done", (value.get("park_reason"), value.get("park_detail"))
            assert reverts and reverts[0] == ([], 1)  # revert only with the home empty and the hold owned
            assert value.get("canary") is None and not (effects.foreign & set(effects.closed))
            assert effects.closed == ([] if other == "reused-name" else [effects.closed[0]])
            assert (waits[0] >= 3) == (other != "none")
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("step", ["select", "repin"])
def test_interrupted_recovery_waits_for_its_own_hold_before_any_cell_mutation(step):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            async def noop(*args, **kwargs):
                return await upgrades.load("codex")
            async def crash(name, detail):
                if effects.crashed:
                    raise Crash()
                if name == step and not effects.fired:
                    effects.fired = effects.crashed = True
                    effects.host = detail["host"]
                    for method in ("drop_hold", "write", "set_cell", "start_services", "revert"):
                        setattr(upgrades, method, noop)
                    raise Crash()
            effects.crashed = effects.fired = False
            effects.hook = crash
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            with pytest.raises(Crash):
                await asyncio.wait_for(upgrades.tasks["codex"], timeout=30)
            effects.crashed, effects.hook = False, None
            host = effects.host
            def foreign(c):  # another writer replaced the stale hold while the daemon was down
                c.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?", (host,))
                c.execute("INSERT INTO v2_spawn_admission_hold(host,held_until,reason,set_at,provider) VALUES (?,?,?,?,NULL)",
                          (host, NOW + 10 ** 6, "deploy", NOW))
                c.commit()
            await store.submit(foreign)
            restarted = Upgrades(runtime, effects, sleep=upgrades.sleep, clock=upgrades.clock)
            unowned, during = [], []
            async def watch(name, detail):
                if name in MUTATIONS and detail.get("host") and not await owned_hold(store, restarted, detail["host"]):
                    unowned.append((name, detail["host"]))
            effects.hook = watch
            waits = [0]
            async def sleep(seconds):
                waits[0] += 1
                during.append(await store.submit(lambda c: c.execute(
                    "SELECT reason FROM v2_spawn_admission_hold WHERE host=?", (host,)).fetchone()[0]))
                if waits[0] == 3:
                    await store.submit(lambda c: (c.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?", (host,)), c.commit()))
                await upgrades.sleep(seconds)
            restarted.sleep = sleep
            calls_before = len(effects.calls)
            await restarted.resume()
            value = await settle(restarted)
            assert value["state"] == "done", (value.get("park_reason"), value.get("park_detail"))
            assert unowned == [] and during[:3] == ["deploy"] * 3  # the other writer's hold was never used or deleted
            first = [n for n, _ in effects.calls[calls_before:]]
            assert first[0] == "services-start"  # cleanup ran at once, before any wait for a hold
            assert await holds(store) == 0 and all(effects.services_up.values())
        finally:
            store.stop()
    asyncio.run(run())


def test_named_rehearsal_waits_for_its_cell_then_cancels_without_fallback():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            before = await pin(runtime)
            target = "host-b:primary"
            request = {"action": "provider-upgrade", "_auth_context": AUTH, "provider": "codex",
                       "version": NEW["codex"], "canary_only": True, "canary_cell": target}
            effects.seat_map[("host-b", "codex", "primary")] = ["host-b:worker"]
            blocked = (await runtime._operation(request))["operation"]
            assert blocked["state"] == "drain_required" and blocked["seats"] == {target: ["host-b:worker"]}
            assert await upgrades.load("codex") is None and not effects.calls
            request["allow_waiting"] = True
            started = (await runtime._operation(request))["operation"]
            assert list(started["cells"]) == [target]
            for _ in range(200):
                value = await upgrades.load("codex")
                if value["cells"][target]["state"] == "waiting_for_drain":
                    break
                await asyncio.sleep(0)
            assert value["cells"][target]["state"] == "waiting_for_drain"
            assert {d["host"] for action, d in effects.calls if action == "stage"} == set(HOSTS)
            assert not effects.canaries and not await holds(store)
            for conflict in ({**request, "canary_cell": "host-a:spare"},
                             {k: v for k, v in request.items() if k != "canary_cell"}):
                with pytest.raises(AccountError, match="provider_upgrade_open"):
                    await runtime._operation(conflict)
            resumed = (await runtime._operation(request))["operation"]
            assert resumed["operation_id"] == started["operation_id"]
            effects.seat_map.clear()
            value = await settle(upgrades)
            assert value["rehearsal_complete"] and value["cells"][target]["state"] == "rolled"
            assert [c[:2] for c in effects.canaries] == [("host-b", "primary")]
            await upgrades.cancel("codex", AUTH)
            final = await settle(upgrades)
            assert final["state"] == "rolled_back" and await pin(runtime) == before and not await holds(store)
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("cell,only", [("host-a:primary", False), ("host-b:primary", True),
                                       ("host-x:missing", True), ("", True), ([], True)])
def test_named_rehearsal_refuses_invalid_or_offline_target_before_staging(cell, only):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.online["host-b"] = False
            with pytest.raises(AccountError, match="provider_upgrade_request_invalid"):
                await runtime._operation({"action": "provider-upgrade", "_auth_context": AUTH, "provider": "codex",
                                          "version": NEW["codex"], "canary_only": only, "canary_cell": cell})
            assert await upgrades.load("codex") is None and not effects.calls
        finally:
            store.stop()
    asyncio.run(run())


def test_rehearsal_stops_after_one_cell_survives_restart_and_cancel_reverses_it():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            before = await pin(runtime)
            await upgrades.start({"provider": "codex", "version": NEW["codex"], "canary_only": True}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "rolling" and value["rehearsal_complete"] and value["next_action"] == "provider cancel"
            assert [c["state"] for c in value["cells"].values()].count("rolled") == 1
            with pytest.raises(AccountError, match="provider_upgrade_open"):
                await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            restarted = Upgrades(runtime, upgrades.effects, sleep=upgrades.sleep, clock=upgrades.clock)
            await restarted.resume()
            again = await settle(restarted)
            assert [c["state"] for c in again["cells"].values()].count("rolled") == 1
            await restarted.cancel("codex", AUTH)
            final = await settle(restarted)
            assert final["state"] == "rolled_back" and await pin(runtime) == before and await holds(store) == 0
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("auth,allowed", [
    (AUTH, True), (OPERATOR, True), (dict(AUTH, stream_id="host-a:worker"), False), ({}, False)])
def test_authority_front_desk_or_operator_only(auth, allowed):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            if allowed:
                value = await upgrades.start({"provider": "codex", "version": NEW["codex"]}, auth)
                # The operation finishes after its caller's seat has gone.
                await store.submit(lambda c: (c.execute("UPDATE sessions SET status='closed' WHERE session_name='front-desk'"), c.commit()))
                done = await settle(upgrades)
                assert done["state"] == "done" and done["commissioner"]["operator"] is (auth is OPERATOR)
            else:
                with pytest.raises(AccountError, match="account_control_unauthorized"):
                    await upgrades.start({"provider": "codex", "version": NEW["codex"]}, auth)
                assert await upgrades.load("codex") is None
        finally:
            store.stop()
    asyncio.run(run())


def test_second_operation_for_the_same_provider_is_refused():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.seat_map[("host-a", "codex", "primary")] = ["host-a:busy"]
            await upgrades.start({"provider": "codex", "version": NEW["codex"], "allow_waiting": True}, AUTH)
            with pytest.raises(AccountError, match="provider_upgrade_open"):
                await upgrades.start({"provider": "codex", "version": "0.170.0"}, AUTH)
            await upgrades.stop(grace=0)
        finally:
            store.stop()
    asyncio.run(run())


def test_blocked_pool_refuses_at_preflight_without_override_or_mutation():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            def blocked(a, b, message, override):
                raise AccountError("account_pool_blocked", pool_id=b.pool_id)
            runtime._pool_decision = blocked
            with pytest.raises(AccountError, match="account_pool_blocked"):
                await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            assert await upgrades.load("codex") is None and effects.calls == []
        finally:
            store.stop()
    asyncio.run(run())


def test_record_is_readable_and_corruption_never_admits():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            await runtime.run(lambda a: (a.conn.execute("INSERT INTO kv VALUES ('provider_cli.upgrade:codex','{')"), a.conn.commit()))
            with pytest.raises(AccountError, match="provider_cli_upgrade_corrupt"):
                await runtime.run(lambda a: record(a.conn, "codex"))
        finally:
            store.stop()
    asyncio.run(run())


MUTATIONS = ("select", "restore", "repin", "services-stop")


async def owned_hold(store, upgrades, host):
    """This operation's own recorded hold is the host's current, unexpired hold."""
    from store import hold_view
    value = await upgrades.load("codex")
    current = await store.submit(lambda c: hold_view(c.execute(
        "SELECT * FROM v2_spawn_admission_hold WHERE host=?", (host,)).fetchone()))
    return current is not None and current == (value.get("holds") or {}).get(host) \
        and float(current["held_until"]) > upgrades.clock()


FOREIGN = {"held_until": NOW + 10 ** 6, "reason": "deploy", "set_at": NOW}


@pytest.mark.parametrize("case", ["cleared-after-select", "replaced-after-select", "lost-before-revert-repin",
                                  "lost-during-rollback-services-stop"])
def test_every_cell_mutation_runs_under_a_current_owned_hold_and_another_writers_hold_is_never_touched(case):
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            unowned, fired, foreign_seen = [], [], []
            def set_foreign(host):
                def write(c):
                    c.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?", (host,))
                    c.execute("INSERT INTO v2_spawn_admission_hold(host,held_until,reason,set_at,provider) VALUES (?,?,?,?,NULL)",
                              (host, FOREIGN["held_until"], FOREIGN["reason"], FOREIGN["set_at"]))
                    c.commit()
                return store.submit(write)
            def clear(host):
                return store.submit(lambda c: (c.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?", (host,)), c.commit()))
            trigger = {"cleared-after-select": "select", "replaced-after-select": "select",
                       "lost-before-revert-repin": "restore", "lost-during-rollback-services-stop": "services-stop"}[case]
            if case == "lost-during-rollback-services-stop":
                effects.fail["canary"] = lambda d: "upgrade_canary_failed" if d["host"] == "host-b" else None
            if case == "lost-before-revert-repin":
                effects.fail["canary"] = lambda d: "upgrade_canary_failed" if not fired else None
            async def hook(name, detail):
                host = detail.get("host")
                if name in MUTATIONS and host and not await owned_hold(store, upgrades, host):
                    unowned.append((name, host))
                rollback = (await upgrades.load("codex"))["state"] == "rolling_back"
                if name == trigger and not fired and (case != "lost-during-rollback-services-stop" or rollback):
                    fired.append(host)
                    if case == "replaced-after-select":
                        await set_foreign(host)
                    else:
                        await clear(host)
            effects.hook = hook
            waits = [0]
            async def sleep(seconds):
                waits[0] += 1
                if case == "replaced-after-select" and fired:
                    foreign_seen.append(await store.submit(lambda c: c.execute(
                        "SELECT reason FROM v2_spawn_admission_hold WHERE host=?", (fired[0],)).fetchone() is not None))
                    if waits[0] >= 4:  # the other writer finishes and clears its own hold
                        await clear(fired[0])
                await upgrades.clock.sleep(seconds)
            upgrades.sleep = sleep
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert fired, "the scenario never triggered"
            assert unowned == [], unowned  # no select, restore, repin or services-stop without an owned hold
            assert value["state"] in {"done", "rolled_back", "parked"}, value
            assert await holds(store) == 0 and all(effects.services_up.values())
            if case == "replaced-after-select":
                assert foreign_seen and all(foreign_seen[:3])  # never used or deleted while it stood
        finally:
            store.stop()
    asyncio.run(run())


def test_a_hold_lost_during_services_stop_stops_before_any_host_config_change():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            cleared = []
            async def hook(name, detail):
                if name == "services-stop" and not cleared:
                    cleared.append(detail["host"])
                    await store.submit(lambda c: (c.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?",
                                                            (detail["host"],)), c.commit()))
            effects.hook = hook
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "done"
            names = [n for n, _ in effects.calls]
            first_stop = names.index("services-stop")
            # The next mutation after the lost hold is restarting services, never a select.
            assert names[first_stop + 1] == "services-start" and "restore" not in names
            assert [c["last_outcome"]["code"] for c in value["cells"].values() if c.get("last_outcome")] == ["upgrade_hold_lost"]
        finally:
            store.stop()
    asyncio.run(run())


class Executor:
    """A synthetic host executor: records each host action the real Effects sends."""

    def __init__(self):
        from types import SimpleNamespace
        self.calls = []
        self.hosts = SimpleNamespace(is_online=lambda host: host == "host-b")

    async def release(self, host, provider, action, op, **fields):
        self.calls.append((action, host, provider, op, fields))
        return {"outcome": "ok", "restored": True}

    async def launcher_descriptors(self, host, provider):
        return [{"label": "fixture." + provider}]

    async def execute(self, binding, action, op, **fields):
        self.calls.append((action, binding.key, op, fields))
        return {"unmanaged": [{"pid": 7, "path": "/opt/fixture/codex"}, "not-a-record"]}


def test_real_effects_send_each_host_action_and_read_seats_from_the_store():
    async def run():
        from provider_cli_upgrade import Effects
        store, runtime = await setup()
        try:
            executor = Executor()
            runtime.executor = executor
            runtime.policy = {**runtime.policy, "executors": {"host-a": {"platform": "darwin-arm64"}, "host-b": {}}}
            effects = Effects(runtime)
            assert effects.hosts() == {"host-a": True, "host-b": True} and effects.platform("host-a") == "darwin-arm64"
            await effects.stage("host-a", "codex", "0.161.0", "darwin-arm64", "op-stage")
            await effects.select("host-a", "codex", "primary", "op-select", release={"version": "0.161.0"})
            assert (await effects.select("host-a", "codex", "primary", "op-select", restore=True))["restored"]
            await effects.services("host-a", "codex", "op-svc", stop=True)
            await effects.services("host-a", "codex", "op-svc", stop=False)
            unmanaged = await effects.unmanaged("host-a", "codex", "primary")
            assert unmanaged == [{"pid": 7, "path": "/opt/fixture/codex"}]
            assert [c[0] for c in executor.calls] == ["release-stage", "release-select", "release-select", "services-stop",
                                                       "services-start", "launcher-status"]
            assert executor.calls[1][4] == {"alias": "primary", "release": {"version": "0.161.0"}, "restore": False}
            assert executor.calls[2][3] == "op-select" and executor.calls[2][4]["restore"] is True
            assert executor.calls[3][4] == {"reconcile": {"managed_launchers": [{"label": "fixture.codex"}]}}
            assert executor.calls[5][2] == "upgrade-unmanaged:" + executor.calls[5][1]
            assert executor.calls[5][3]["reconcile"] == {"managed_launchers": [{"label": "fixture.codex"}],
                                                          "name_unmanaged": True}
            # Seats come from open sessions bound to that home; close_canary closes only its own binding.
            bound = await runtime.run(lambda a: a._available(a._cell("host-a", "codex", "primary")))
            await store.open_session("host-a", "canary-seat", session_generation="g1", provider="codex",
                                     account_binding=bound.public())
            assert await effects.seats("host-a", "codex", "primary") == ["host-a:canary-seat"]
            mine = {"host": "host-a", "session_name": "canary-seat", "generation": bound.generation, "seat_generation": "g1"}
            assert not await effects.close_canary("codex", {**mine, "generation": "another-login"})
            assert not await effects.close_canary("codex", {**mine, "seat_generation": "another-seat"})
            assert await effects.seats("host-a", "codex", "primary") == ["host-a:canary-seat"]
            assert await effects.close_canary("codex", mine)
            assert await effects.seats("host-a", "codex", "primary") == []
        finally:
            store.stop()
    asyncio.run(run())


def test_cancel_waits_for_a_seat_on_a_rolled_cell_then_finishes():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            before = await pin(runtime)
            await upgrades.start({"provider": "codex", "version": NEW["codex"], "canary_only": True}, AUTH)
            value = await settle(upgrades)
            rolled = next(k for k, c in value["cells"].items() if c["state"] == "rolled")
            host, alias = rolled.split(":")
            effects.seat_map[(host, "codex", alias)] = [host + ":busy"]
            await upgrades.cancel("codex", AUTH)
            for _ in range(200):
                await asyncio.sleep(0)
                value = await upgrades.load("codex")
                if value["cells"][rolled].get("rollback_waiting"):
                    break
            assert value["state"] == "rolling_back" and value["cells"][rolled]["seats"] == [host + ":busy"]
            assert await pin(runtime) == before
            effects.seat_map.clear()
            final = await settle(upgrades)
            assert final["state"] == "rolled_back" and await holds(store) == 0
        finally:
            store.stop()
    asyncio.run(run())


def test_a_lost_promotion_reply_is_read_back_from_its_receipt(monkeypatch):
    async def run():
        import provider_cli_initial
        store, runtime, upgrades, effects = await fleet()
        try:
            original = provider_cli_initial.set_pair
            async def lost(runtime_, message, **kwargs):
                await original(runtime_, message, **kwargs)
                raise ConnectionResetError("reply lost")
            monkeypatch.setattr(provider_cli_initial, "set_pair", lost)
            before = await pin(runtime)
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "done" and value["pin_revision"] == before["revision"] + 1
            assert (await pin(runtime))["revision"] == before["revision"] + 1
        finally:
            store.stop()
    asyncio.run(run())


def test_a_partial_services_stop_still_restarts_services_and_releases_the_hold():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            async def hook(name, detail):
                if name == "services-stop":
                    effects.services_up[detail["host"]] = False  # some services went down before the refusal
            effects.hook = hook
            effects.fail["services-stop"] = lambda d: "maintenance_service_busy"
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "parked" and value["park_reason"] == "maintenance_service_busy"
            assert all(effects.services_up.values()) and await holds(store) == 0
            assert any(name == "services-start" for name, _ in effects.calls)
            assert not any(name == "select" for name, _ in effects.calls)
        finally:
            store.stop()
    asyncio.run(run())


def test_in_flight_counts_this_provider_and_unreadable_reservations_only():
    from provider_cli_upgrade import Effects
    class Store:
        async def reservations(self):
            return [{"host": "host-a", "payload": json.dumps({"provider": "claude"})},
                    {"host": "host-a", "payload": {"open_fields": {"provider": "codex"}}},
                    {"host": "host-a", "payload": "{not json"},
                    {"host": "host-b", "payload": {"provider": "codex"}}]
    class Runtime:
        store = Store()
    effects = Effects(Runtime())
    assert asyncio.run(effects.in_flight("host-a", "codex")) == 2
    assert asyncio.run(effects.in_flight("host-a", "claude")) == 2
    assert asyncio.run(effects.in_flight("host-c", "codex")) == 0


def test_pin_status_names_candidate_cells_and_a_stale_client_after_abandon():
    async def run():
        store, runtime, upgrades, effects = await fleet()
        try:
            effects.fail["services-stop"] = lambda d: "maintenance_service_busy" if len(effects.canaries) == 1 else None
            await upgrades.start({"provider": "codex", "version": NEW["codex"]}, AUTH)
            value = await settle(upgrades)
            assert value["state"] == "parked"
            rolled = {k for k, c in value["cells"].items() if c["state"] == "rolled"}
            status = await runtime.pin_status()
            reasons = {c["host"] + ":" + c["account"]: c["reason"] for c in status["cells"]}
            assert {k for k, r in reasons.items() if r == "upgrade_candidate"} == rolled
            assert [o["operation_id"] for o in status["upgrade_operations"]] == [value["operation_id"]]
            assert status["fleet_complete"] is False
            await upgrades.abandon("codex", "fixture", AUTH)
            status = await runtime.pin_status()
            assert status["upgrade_operations"] == []
            reasons = {c["host"] + ":" + c["account"]: c["reason"] for c in status["cells"]}
            assert {k for k, r in reasons.items() if r == "pin_mismatch"} == rolled
            from provider_cli_pin import check
            host, alias = next(iter(rolled)).split(":")
            bound = (await generations(runtime))[(host, alias)]
            with pytest.raises(AccountError, match="provider_cli_pin_mismatch"):
                await runtime.run(lambda a: check(a, bound))
        finally:
            store.stop()
    asyncio.run(run())
