"""A provider-scoped admission hold refuses only that provider at every admission site."""
import asyncio
import json

import pytest

from provider_accounts import AccountError
from store import _admission_held, hold_view
from .test_connection_logging import daemon  # noqa: F401 - fixture
from .test_fleet_account_controls import HOST, PROVIDERS, account_daemon, operator, spawn_request

OTHER = {"codex": "claude", "claude": "codex"}


def scoped_hold(conn, provider, *, until=4102444800.0, reason="provider upgrade"):
    conn.execute("INSERT INTO v2_spawn_admission_hold(host,held_until,reason,set_at,provider) VALUES (?,?,?,?,?)",
                 (HOST, until, reason, 1.0, provider))
    conn.commit()


async def write(store, fn):
    return await store.submit(fn)


@pytest.mark.parametrize("scope", PROVIDERS)
@pytest.mark.parametrize("keyed", [False, True], ids=["reserve", "atomic-claim"])
def test_scoped_hold_refuses_only_its_provider_at_spawn_admission(daemon, tmp_path, scope, keyed):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            await write(daemon.store, lambda c: scoped_hold(c, scope))
            for provider in PROVIDERS:
                request = spawn_request(provider, alias="primary")
                if keyed:
                    request["idempotency_key"] = f"scope-{provider}-{'k' * 20}"
                reply = await socket.rpc(request)
                if provider == scope:
                    assert reply.get("error_code") == "spawn_frozen", reply
                else:
                    assert reply["type"] == "spawn.ok", reply
            status = await daemon.spawnctl.spawn_status({"target": "absent", "host": HOST}, HOST)
            assert status["hold"]["provider"] == scope
    asyncio.run(run())


def test_unscoped_and_deploy_freeze_over_scoped_hold_refuse_both(daemon, tmp_path):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            await write(daemon.store, lambda c: scoped_hold(c, "codex"))
            # A deploy/operator freeze over an upgrade hold becomes host-wide.
            await daemon.store.set_spawn_admission_hold(HOST, held_until=runtime.clock() + 600, reason="deploy")
            held = await daemon.store.get_spawn_admission_hold(HOST)
            assert "provider" not in held
            for provider in PROVIDERS:
                reply = await socket.rpc(spawn_request(provider, alias="primary"))
                assert reply.get("error_code") == "spawn_frozen", reply
            assert native.created == 0
    asyncio.run(run())


@pytest.mark.parametrize("scope", PROVIDERS)
def test_admit_launch_refuses_only_the_scoped_provider(daemon, tmp_path, scope):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native):
            await write(daemon.store, lambda c: scoped_hold(c, scope))
            for provider in PROVIDERS:
                account = await runtime.run(lambda a, p=provider: a.select(host=HOST, provider=p, alias="primary"))
                row = {"provider": provider, "session_generation": "g-" + provider, "account_binding": account.public(),
                       "host": HOST, "stream_id": f"{HOST}:admit-{provider}"}
                message = {"host": HOST, "session_name": "admit-" + provider}
                if provider == scope:
                    with pytest.raises(AccountError, match="provider_cli_pin_unavailable"):
                        await runtime.admit_launch(row, message=message)
                else:
                    await runtime.admit_launch(row, message=message)
    asyncio.run(run())


def test_store_admission_check_scope_semantics():
    import sqlite3
    from store import SPAWN_ADMISSION_HOLD_DDL
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(SPAWN_ADMISSION_HOLD_DDL)
    scoped_hold(conn, "codex")
    assert _admission_held(conn, HOST, 2.0, "codex")
    assert not _admission_held(conn, HOST, 2.0, "claude")
    assert _admission_held(conn, HOST, 2.0, None)  # an unresolved provider counts as a match
    assert _admission_held(conn, HOST, 2.0)
    conn.execute("UPDATE v2_spawn_admission_hold SET provider=NULL")
    assert _admission_held(conn, HOST, 2.0, "claude") and _admission_held(conn, HOST, 2.0, "codex")
    assert "provider" not in hold_view(conn.execute("SELECT * FROM v2_spawn_admission_hold").fetchone())


def seal_canary(conn, provider, request, *, generation="canary-gen", account="primary"):
    from provider_cli_upgrade import KEY
    held = hold_view(conn.execute("SELECT * FROM v2_spawn_admission_hold WHERE host=?", (HOST,)).fetchone())
    value = {"operation_id": "op-1", "provider": provider, "state": "rolling",
             "canary": {"host": HOST, "session_name": request["session_name"], "request": request,
                        "hold": held, "account": account, "generation": generation}}
    conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (KEY + provider, json.dumps(value)))
    conn.commit()


@pytest.mark.parametrize("case", ["sealed", "unmarked", "altered", "foreign-hold", "closed-operation"])
def test_sealed_canary_is_the_only_request_admitted_under_its_own_hold(daemon, tmp_path, case):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native):
            await write(daemon.store, lambda c: scoped_hold(c, "codex"))
            request = {**spawn_request("codex", alias="primary"), "session_name": "upgrade-canary",
                       "idempotency_key": "c" * 32, "visibility": "hidden", "objective": "Provider CLI upgrade canary"}
            request.pop("type")
            account = await runtime.run(lambda a: a.select(host=HOST, provider="codex", alias="primary"))
            from provider_cli_upgrade import canary_auth, wire_fields
            await write(daemon.store, lambda c: seal_canary(c, "codex", wire_fields(request), generation=account.generation))
            message = {**request, "_provider_cli_upgrade_canary": "op-1", "_auth_context": canary_auth()}
            if case == "unmarked":
                message.pop("_provider_cli_upgrade_canary")
            elif case == "altered":
                message["objective"] = "Something else"
            elif case == "foreign-hold":
                await daemon.store.set_spawn_admission_hold(HOST, held_until=runtime.clock() + 600, reason="deploy")
            elif case == "closed-operation":
                await write(daemon.store, lambda c: (c.execute(
                    "UPDATE kv SET v=json_set(v,'$.state','rolled_back') WHERE k='provider_cli.upgrade:codex'"), c.commit()))
            from main import attach_spawnctl_reactions
            attach_spawnctl_reactions(daemon.spawnctl)  # the wired hook decides the canary; core never imports it
            if case == "sealed":
                reply = await daemon.spawnctl.spawn(message, HOST)
                assert reply["type"] == "spawn.ok", reply
            else:
                from sessions import VerbError
                with pytest.raises((VerbError, AccountError)) as exc:
                    await daemon.spawnctl.spawn(message, HOST)
                # Refused at the carried-choice check or at the hold, never admitted.
                assert str(getattr(exc.value, "code", exc.value)) in {
                    "spawn_frozen", "account_control_unauthorized", "provider_cli_pin_unavailable"}, exc.value
            assert native.created == (1 if case == "sealed" else 0)
    asyncio.run(run())


@pytest.mark.parametrize("hook", ["absent", "refuses", "admits"])
@pytest.mark.parametrize("keyed", [False, True], ids=["reserve", "atomic-claim"])
def test_store_admission_decides_a_canary_only_through_the_wired_hook(daemon, keyed, hook):  # noqa: F811
    """Both store transactions ask the hook spawn control passes in; with no hook a held
    canary is refused, so the decision never depends on chat core importing the feature."""
    calls = []

    def admits(conn, message, now, *, host, session_name):
        calls.append((message["_provider_cli_upgrade_canary"], host, session_name))
        return message if hook == "admits" else None

    async def run():
        await write(daemon.store, lambda c: scoped_hold(c, "codex"))
        options = {"admission_provider": "codex", "upgrade_canary": {"_provider_cli_upgrade_canary": "op-1"},
                   **({} if hook == "absent" else {"upgrade_canary_admits": admits})}
        if keyed:
            claim = await daemon.store.atomic_claim_or_replay(
                HOST, "hook-canary", idempotency_key="h" * 32, request_payload_hash="p", ttl_s=60,
                refuse_if_held=True, **options)
            return claim["status"] == "claimed"
        return await daemon.store.reserve_stream_id(HOST, "hook-canary", ttl_s=60, refuse_if_held=True, **options)

    assert asyncio.run(run()) is (hook == "admits")
    assert calls == ([] if hook == "absent" else [("op-1", HOST, "hook-canary")])


def test_real_effects_canary_request_is_admitted_at_every_admission_point(daemon, tmp_path, monkeypatch):  # noqa: F811
    """The exact request run_canary builds, sent by the real Effects.canary through real spawn control:
    admitted by the precheck, the claim transaction and admit_launch under its own scoped hold."""
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native):
            from _shared.spawn_profiles import resolve_test_profile, test_prompt_tuple
            from provider_cli_upgrade import Effects, canary_request
            await write(daemon.store, lambda c: scoped_hold(c, "codex"))
            account = await runtime.run(lambda a: a.select(host=HOST, provider="codex", alias="primary"))
            model, effort = test_prompt_tuple("codex", resolve_test_profile())
            request, marker = canary_request("codex", HOST, "primary", model, effort, "ab" * 8)
            await write(daemon.store, lambda c: seal_canary(c, "codex", request, generation=account.generation))
            async def tail(stream, limit=200):
                return [{"kind": "ASSIST_TEXT", "text": marker}]
            monkeypatch.setattr(daemon.store, "fetch_session_event_tail", tail)
            result = await Effects(runtime).canary({"operation_id": "op-1"}, {**request, "_marker": marker})
            assert native.created == 1
            assert result["binding"]["generation"] == account.generation and result["admission"] is not None
            row = await daemon.store.fetch_session(HOST, request["session_name"])
            assert row["status"] == "closed"  # the canary closes its own seat
    asyncio.run(run())


@pytest.mark.parametrize("case", ["owned", "same-login-reused-name", "replaced-between-lookup-and-close"])
def test_close_canary_closes_only_the_exact_seat_generation_it_spawned(daemon, tmp_path, case):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native):
            from provider_cli_upgrade import Effects
            account = await runtime.run(lambda a: a.select(host=HOST, provider="codex", alias="primary"))
            binding = account.public()
            name = "upgrade-canary-codex-fixture"
            owned = (await daemon.store.open_session(HOST, name, session_generation="seat-one", provider="codex",
                                                     account_binding=binding))["session_generation"]
            await daemon.store.open_session(HOST, "operator-seat", session_generation="other", provider="codex",
                                            account_binding=binding)
            canary = {"host": HOST, "session_name": name, "account": "primary", "generation": account.generation,
                      "seat_generation": owned}
            if case == "same-login-reused-name":
                # The canary seat closed and an ordinary seat reused its name on the same login.
                await daemon.sessions.close(HOST, name, "fixture", expected_generation=owned)
                await daemon.store.open_session(HOST, name, session_generation="seat-two", provider="codex",
                                                account_binding=binding)
            if case == "replaced-between-lookup-and-close":
                real_fetch = daemon.store.fetch_session
                replaced = []
                async def fetch_then_replace(host, session_name):
                    row = await real_fetch(host, session_name)
                    if session_name == name and not replaced:
                        replaced.append(True)
                        await daemon.sessions.close(HOST, name, "fixture", expected_generation=owned)
                        await daemon.store.open_session(HOST, name, session_generation="seat-two", provider="codex",
                                                        account_binding=binding)
                    return row
                daemon.store.fetch_session = fetch_then_replace
            closed = await Effects(runtime).close_canary("codex", canary)
            daemon.store.fetch_session = real_fetch if case == "replaced-between-lookup-and-close" else daemon.store.fetch_session
            row = await daemon.store.fetch_session(HOST, name)
            other = await daemon.store.fetch_session(HOST, "operator-seat")
            assert other["status"] != "closed"  # an unrelated seat is never touched
            if case == "owned":
                assert closed and row["status"] == "closed" and row["session_generation"] == owned
            else:
                assert not closed and row["session_generation"] == "seat-two" and row["status"] != "closed"
    asyncio.run(run())


def test_the_ordinary_canary_close_never_closes_a_seat_that_replaced_it(daemon, tmp_path, monkeypatch):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native):
            from _shared.spawn_profiles import resolve_test_profile, test_prompt_tuple
            from provider_cli_upgrade import Effects, canary_request
            await write(daemon.store, lambda c: scoped_hold(c, "codex"))
            account = await runtime.run(lambda a: a.select(host=HOST, provider="codex", alias="primary"))
            model, effort = test_prompt_tuple("codex", resolve_test_profile())
            request, marker = canary_request("codex", HOST, "primary", model, effort, "cd" * 8)
            await write(daemon.store, lambda c: seal_canary(c, "codex", request, generation=account.generation))
            seats = []
            async def on_seat(generation):
                seats.append(generation)
            async def tail(stream, limit=200):
                # The canary seat is replaced under the same name before the canary closes it.
                name = request["session_name"]
                row = await daemon.store.fetch_session(HOST, name)
                if row["session_generation"] != "replacement":
                    await daemon.sessions.close(HOST, name, "fixture", expected_generation=row["session_generation"])
                    await daemon.store.open_session(HOST, name, session_generation="replacement", provider="codex",
                                                    account_binding=account.public())
                return [{"kind": "ASSIST_TEXT", "text": marker}]
            monkeypatch.setattr(daemon.store, "fetch_session_event_tail", tail)
            try:
                await Effects(runtime).canary({"operation_id": "op-1"}, {**request, "_marker": marker}, on_seat=on_seat)
            except Exception:  # noqa: BLE001 - the result check may refuse the replaced seat
                pass
            row = await daemon.store.fetch_session(HOST, request["session_name"])
            assert seats and seats[0] != "replacement"  # the spawned seat's own generation was recorded first
            assert row["session_generation"] == "replacement" and row["status"] != "closed"
    asyncio.run(run())
