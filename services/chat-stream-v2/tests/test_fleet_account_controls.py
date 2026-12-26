"""Fleet account decisions through an isolated daemon and fake native effects."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

import launch
from _shared.spawn_profiles import catalog
from account_runtime import AccountRuntime
from account_notices import CHILD, CLOSED_INPUT, EXEMPT, INPUT_REFUSED, LIMIT, PARENT, SUMMARY
from assistant_authority_restore import DDL as AUTHORITY_RESTORE_DDL
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from assistant_restore import AssistantRestore
from comms import Comms
from main import attach_spawnctl_reactions
from outbound_notices import OutboundNoticeQueue
from provider_accounts import AccountError
from recovery import DaffRecovery
from sessions import VerbError
from spawnctl import SpawnCtl
from store import STREAM_TOKEN_HASH_VERSION
from submission_events import EventProof, EventWatermark
from .test_account_rotation import binding, observation
from .test_connection_logging import ScriptedSocket, connected, daemon, issue_seat, signed_hello
from .test_send_semantics import FakeTmux
from .test_spawn_cancel_fence_holes import ReconTmux, _drain

HOST = "fixture"
PROVIDERS = ("claude", "codex")


def test_retired_launch_policy_and_route_are_absent():
    daemon_source = Path(__file__).resolve().parents[1]
    repo = daemon_source.parents[1]
    retired = ("launch_access", "spawn.manual", "operator_new_chat", "launch_origin")
    paths = [*daemon_source.glob("*.py"), *(repo / "main").rglob("*.js"),
             *(repo / "renderer").rglob("*.js")]
    remaining = [
        (str(path.relative_to(repo)), term)
        for path in paths for term in retired if term in path.read_text(encoding="utf-8")
    ]
    assert not remaining


class NativeBoundary(ReconTmux, FakeTmux):
    def __init__(self):
        ReconTmux.__init__(self)
        FakeTmux.__init__(self)
        self.screen = "READY\n❯\n⏵⏵ bypass permissions\n›\ngpt-fixture high"
        self.pretrusted = []
        self.closed = []

    async def capture(self, name, **kwargs):
        return await FakeTmux.capture(self, name)

    async def pretrust_codex_cwd(self, cwd, **kwargs):
        self.pretrusted.append(cwd)

    async def kill_session(self, name):
        self.closed.append(name)
        await super().kill_session(name)

    async def watermark(self, stream):
        return EventWatermark(stream, 0, "reachable")

    async def wait(self, stream, *, expected_text, watermark, timeout_s):
        assert expected_text in self.pastes
        return EventProof("proven", stream, watermark.daemon_seq, event_id=1)

    async def lookup(self, stream, *, expected_text, watermark):
        if expected_text in self.pastes:
            return EventProof("proven", stream, watermark.daemon_seq, event_id=1)
        return EventProof("absent", stream, watermark.daemon_seq)

    async def wait_for_initial_user_event(self, stream, *, expected_text, timeout_s):
        assert stream.split(":", 1)[1] in self.live
        assert expected_text
        return EventProof("proven", stream, 0, event_id=1)


@asynccontextmanager
async def operator(server):
    async with connected(server, ScriptedSocket("198.51.100.20")) as (socket, welcome, _):
        _, hello = signed_hello(server, welcome)
        assert (await socket.rpc(hello))["type"] == "ready"
        yield socket


@asynccontextmanager
async def account_daemon(server, tmp_path):
    native = NativeBoundary()
    server.sessions.tmux = native
    ctl = SpawnCtl(server.store, server.sessions, tmux=native,
                   submission_proof=native,
                   machine=launch.local_machine(HOST, cwd=str(tmp_path), codex_bin="/fixture/provider"))
    comms = Comms(server.store, server.sessions, ctl, attachment_root=tmp_path / "attachments",
                  submission_proof=native)
    server.spawnctl = ctl
    server.comms = comms
    attach_spawnctl_reactions(ctl)
    runtime = AccountRuntime(server.store, server.sessions, policy={"enabled": True})
    runtime.attach(server, ctl, comms)
    runtime.outbound = OutboundNoticeQueue(server.store, comms)
    for provider in PROVIDERS:
        for alias in ("primary", "restricted"):
            account = replace(binding(alias, HOST, provider), home=str(tmp_path / provider / alias))
            await runtime.run(lambda accounts: accounts.register(account))
        await runtime.run(lambda accounts: accounts.set_default(host=HOST, provider=provider, alias="primary"))
    try:
        yield runtime, native
    finally:
        await _drain(ctl)


def spawn_request(provider, alias="restricted"):
    inventory = catalog()
    model, effort = inventory["profiles"]["desktop_manual"][provider]
    return {
        "type": "spawn", "schema": "SpawnRequestV2", "host": HOST, "provider": provider,
        "model": model, "effort": effort, "spawn_profile": "desktop_manual",
        "catalog_version": inventory["catalog_version"], "resolution_source": "profile_default",
        "account": alias,
    }


async def restrict(socket, runtime, provider, *, at_ceiling=False, reading_available=True):
    if at_ceiling:
        account = await runtime.run(lambda accounts: accounts.select(host=HOST, provider=provider, alias="restricted"))
        now = runtime.clock()
        reading = observation(account, now)
        reading["windows"]["weekly"]["reset_at"] = now + 10_000
        await runtime.record_observation(account, reading)
    reply = await socket.rpc({
        "type": "account", "action": "pool-control-set", "provider": provider,
        "pool_id": "pool-restricted", "expected_revision": 0, "operation_id": f"fixture-{provider}",
        "blocked": not at_ceiling, "stop_pct": 21 if at_ceiling else None,
        "window": "weekly" if at_ceiling else None,
        "reason": "Fixture pool control", "authority_ref": "fixture-authority",
    })
    assert reply["type"] == "account.ok", reply
    if at_ceiling and not reading_available:
        runtime.clock = lambda: now + 7201


def agent_request(token, stream):
    return {"stream_token": token, "from_stream_id": stream}


async def bound_seat(server, runtime, name, provider, alias, **fields):
    account = await runtime.run(lambda accounts: accounts.select(host=HOST, provider=provider, alias=alias))
    model, effort = catalog()["profiles"]["desktop_manual"][provider]
    row = await server.store.open_session(
        HOST, name, provider=provider, role="worker", pane_status="pane_alive",
        effective_model=model, effective_effort=effort, account_binding=account.public(), **fields,
    )
    token = "fixture-token-" + name
    assert await server.store.grant_stream_token(
        HOST, name, hashlib.sha256(token.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION,
    ) == "ok"
    return row, token


async def set_composite(server, primary, advisor=None):
    config = AssistantCompositeConfig.from_env({
        "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
        "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": primary["stream_id"],
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": primary["session_generation"],
        "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": advisor["stream_id"] if advisor else "",
    })
    server.assistant_composite = AssistantComposite(server.store, config=config)
    await server.assistant_composite.load_binding()
    server.sessions.assistant.front_desk = server.assistant_composite


async def notices(server):
    return await server.store.submit(lambda conn: [dict(row) for row in conn.execute(
        "SELECT kind, recipient_stream_id FROM v2_outbound_notices ORDER BY rowid"
    )])


def bind_peer(server, *, online):
    remote = NativeBoundary()
    peer = "fixture-peer"
    probes = []

    async def probe(host):
        assert host == peer
        probes.append(host)
        return online

    async def ensure_reachable(host, verb):
        assert host == peer
        raise AssertionError(f"{verb} consulted the closed target's host")

    server.sessions.hosts = server.comms.hosts = SimpleNamespace(
        is_local=lambda host: host == HOST,
        known=lambda host: host in {HOST, peer},
        probe_once=probe, ensure_reachable=ensure_reachable,
        tmux_for=lambda host: server.sessions.tmux if host == HOST else remote,
    )
    return peer, remote, probes


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("at_ceiling", [False, True], ids=["blocked", "ceiling"])
def test_operator_explicit_ordinary_spawn_admits_and_overrides(daemon, tmp_path, provider, at_ceiling):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            await restrict(socket, runtime, provider, at_ceiling=at_ceiling)
            reply = await socket.rpc(spawn_request(provider))
            assert reply["type"] == "spawn.ok", (reply, native.created)
            assert native.created == 1
            readback = await socket.rpc({"type": "account", "action": "status"})
            [override] = readback["seat_overrides"]
            assert override["stream"] == reply["stream_id"] and override["active"]
            assert override["reason"] == "operator pass" and override["revision"] == 1
            token, sender = await issue_seat(daemon)
            async with connected(daemon) as (agent, _, _):
                delivery = await agent.rpc({
                    **agent_request(token, sender), "type": "send", "stream_id": reply["stream_id"],
                    "message": "Agent input to the operator placement",
                })
            assert delivery.get("submission_confirmed") is True or delivery.get("action_committed") is True, delivery
            assert len(native.pastes) == 1 and "Agent input to the operator placement" in native.pastes[0]

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_one_spawn_override_allows_agent_input_from_first_turn(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            token, sender = await issue_seat(daemon)
            await restrict(socket, runtime, provider)
            spawned = await socket.rpc({
                **spawn_request(provider), "pool_override_reason": "Fixture approved exception",
                "pool_authority_ref": "fixture-order",
            })
            assert spawned["type"] == "spawn.ok", spawned
            assert native.created == 1
            status = await socket.rpc({"type": "account", "action": "status"})
            [override] = status["seat_overrides"]
            assert override["stream"] == spawned["stream_id"] and override["active"]
            assert override["reason"] == "Fixture approved exception" and override["authority_ref"] == "fixture-order"
            async with connected(daemon) as (agent, _, _):
                reply = await agent.rpc({
                    **agent_request(token, sender), "type": "send", "stream_id": spawned["stream_id"],
                    "message": "Fixture agent input",
                })
            assert reply.get("submission_confirmed") is True or reply.get("action_committed") is True, reply
            assert len(native.pastes) == 1 and "Fixture agent input" in native.pastes[0]

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_launch_override_is_absent_on_eligible_launch_and_does_not_inherit(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            eligible = await socket.rpc(spawn_request(provider))
            assert eligible["type"] == "spawn.ok", eligible
            assert not (await socket.rpc({"type": "account", "action": "status"}))["seat_overrides"]
            await restrict(socket, runtime, provider)
            restricted = await socket.rpc(spawn_request(provider))
            assert restricted["type"] == "spawn.ok", restricted
            host, session = restricted["stream_id"].split(":", 1)
            token_path = launch.stream_token_file_for(daemon.spawnctl.machine, session)
            holder_token = dict(native.staged)[token_path].decode()
            async with connected(daemon) as (agent, _, _):
                refused = await agent.rpc({
                    **agent_request(holder_token, restricted["stream_id"]), **spawn_request(provider),
                    "parent_stream_id": restricted["stream_id"], "objective": "Test child noninheritance",
                })
            assert refused.get("error_code") == "account_pool_blocked" and native.created == 2, refused
            source = await daemon.store.fetch_session(host, session)
            await daemon.sessions.open(
                host, session, provider=provider, account_binding=source["account_binding"],
                session_generation="replacement-without-override",
            )
            readback = await socket.rpc({"type": "account", "action": "status"})
            [override] = readback["seat_overrides"]
            assert override["generation"] == source["session_generation"] and override["active"] is False
            token, sender = await issue_seat(daemon)
            async with connected(daemon) as (agent, _, _):
                for target in (eligible["stream_id"], restricted["stream_id"]):
                    refusal = await agent.rpc({
                        **agent_request(token, sender), "type": "send", "stream_id": target,
                        "message": "Fixture input with no active override",
                    })
                    assert refusal.get("error_code") == "pool_blocked", refusal
            assert not native.pastes

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_close_seats_has_an_authenticated_dry_run(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            account = await runtime.run(lambda accounts: accounts.select(host=HOST, provider=provider, alias="restricted"))
            await daemon.store.open_session(HOST, "target", provider=provider, pane_status="pane_alive",
                                            account_binding=account.public())
            native.live.add("target")
            reply = await socket.rpc({
                "type": "account", "action": "close-seats", "provider": provider, "pool_id": account.pool_id,
                "reason": "Fixture dry run", "dry_run": True,
            })
            assert reply["type"] == "account.ok", reply
            assert native.kill_calls == 0
            assert (await daemon.store.fetch_session(HOST, "target"))["status"] == "open"

    asyncio.run(run())


def close_request(provider, **extra):
    return {"type": "account", "action": "close-seats", "provider": provider,
            "pool_id": "pool-restricted", "reason": "Account cleanup fixture", **extra}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_close_seats_plans_leaf_first_and_transfers_survivors(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            primary, _ = await bound_seat(daemon, runtime, "front-desk", provider, "primary")
            victim, _ = await bound_seat(daemon, runtime, "victim", provider, "restricted", working=True)
            child, _ = await bound_seat(daemon, runtime, "child", provider, "restricted",
                                       parent_stream_id=victim["stream_id"])
            keep, _ = await bound_seat(daemon, runtime, "keep", provider, "restricted",
                                      parent_stream_id=victim["stream_id"])
            survivor, _ = await bound_seat(daemon, runtime, "survivor", provider, "primary",
                                          parent_stream_id=child["stream_id"])
            advisor, _ = await bound_seat(daemon, runtime, "advisor", provider, "restricted")
            await set_composite(daemon, primary, advisor)
            native.live.update({"front-desk", "victim", "child", "keep", "survivor", "advisor"})
            request = close_request(provider, keep=[keep["stream_id"]])
            invalid = await socket.rpc({**request, "keep": [survivor["stream_id"]]})
            assert invalid.get("error_code") == "account_close_invalid_keep", invalid
            preview = await socket.rpc({**request, "dry_run": True})
            assert preview["type"] == "account.ok" and not preview["failed"], preview
            assert not native.closed
            result = await socket.rpc(request)
            assert result["type"] == "account.ok" and not result["failed"], result
            assert result["seats"] == preview["seats"]
            assert {(row["stream_id"], row["outcome"]) for row in result["seats"]} == {
                (victim["stream_id"], "closed"), (child["stream_id"], "closed"),
                (keep["stream_id"], "kept"), (advisor["stream_id"], "exempt"),
            }
            assert native.closed == ["child", "victim"]
            for name in ("child", "victim"):
                stored = await daemon.store.fetch_session(HOST, name)
                assert stored["close_kind"] == "account_control" and stored["close_reason"] == request["reason"]
                assert stored["account_binding"]["pool_id"] == "pool-restricted"
            for name in ("keep", "survivor"):
                stored = await daemon.store.fetch_session(HOST, name)
                assert stored["status"] == "open" and stored["parent_stream_id"] == primary["stream_id"]

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_close_seats_and_send_through_a_peer(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            peer, remote, probes = bind_peer(daemon, online=True)
            account = replace(binding("restricted", peer, provider), home=str(tmp_path / peer / provider))
            await runtime.run(lambda accounts: accounts.register(account))
            primary, _ = await bound_seat(daemon, runtime, "front-desk", provider, "primary")
            await set_composite(daemon, primary)
            await daemon.store.open_session(
                peer, "target", provider=provider, account_binding=account.public(), pane_status="pane_alive",
            )
            remote.live.add("target")
            preview = await socket.rpc(close_request(provider, dry_run=True))
            assert not remote.closed
            result = await socket.rpc(close_request(provider))
            assert result["seats"] == preview["seats"] and result["seats"][0]["outcome"] == "closed", result
            assert remote.closed == ["target"] and not native.closed and probes
            bind_peer(daemon, online=False)
            token, sender = await issue_seat(daemon)
            async with connected(daemon) as (agent, _, _):
                counts = []
                for number in (1, 2, 2, 3, 4):
                    reply = await agent.rpc({
                        **agent_request(token, sender), "type": "send", "stream_id": f"{peer}:target",
                        "message": "Fixture agent input", "request_id": f"closed-{number}",
                    })
                    assert reply["error_code"] == "seat_closed_by_account_control", reply
                    assert reply["provider"] == provider and reply["account"] == "restricted"
                    assert reply["reason"] == "Account cleanup fixture" and reply["do_not_retry"] is True
                    counts.append(sum(notice["kind"] == CLOSED_INPUT for notice in await notices(daemon)))
            assert counts == [0, 0, 0, 1, 1] and not native.pastes

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_restricted_kept_seats_receive_close_and_transfer_notices(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            primary, _ = await bound_seat(daemon, runtime, "front-desk", provider, "primary")
            await set_composite(daemon, primary)
            parent, _ = await bound_seat(daemon, runtime, "parent", provider, "restricted")
            target, _ = await bound_seat(daemon, runtime, "target", provider, "restricted",
                                         parent_stream_id=parent["stream_id"])
            child, _ = await bound_seat(daemon, runtime, "child", provider, "restricted",
                                        parent_stream_id=target["stream_id"])
            native.live.update({"front-desk", "parent", "target", "child"})
            await restrict(socket, runtime, provider)
            response = await socket.rpc(close_request(provider, keep=[parent["stream_id"], child["stream_id"]]))
            assert not response["failed"], response
            expected = {
                (PARENT, parent["stream_id"]), (CHILD, child["stream_id"]), (SUMMARY, primary["stream_id"]),
            }
            queued = [(row["kind"], row["recipient_stream_id"]) for row in await notices(daemon)]
            assert set(queued) == expected and len(queued) == len(expected), queued
            await runtime.outbound.drain_once(kinds={PARENT, CHILD, SUMMARY}, force=True)
            delivered = await daemon.store.submit(lambda conn: conn.execute(
                "SELECT kind,recipient_stream_id,delivered_at,last_error FROM v2_outbound_notices",
            ).fetchall())
            assert {(row[0], row[1]) for row in delivered if row[2]} == expected, [tuple(row) for row in delivered]
            assert len(native.pastes) == 3

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_close_seats_pending_target_preserves_it_and_its_ancestors(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            primary, _ = await bound_seat(daemon, runtime, "front-desk", provider, "primary")
            parent, _ = await bound_seat(daemon, runtime, "parent", provider, "restricted")
            child, _ = await bound_seat(daemon, runtime, "blocked-child", provider, "restricted",
                                       parent_stream_id=parent["stream_id"])
            survivor, _ = await bound_seat(daemon, runtime, "unmoved-child", provider, "primary",
                                          parent_stream_id=child["stream_id"])
            await set_composite(daemon, primary)
            native.live.update({"parent", "blocked-child", "unmoved-child"})
            assert await daemon.store.reserve_stream_id(HOST, "pending", ttl_s=60, request_id="fixture", nonce="fixture")
            assert await daemon.store.record_spawn_intent(
                HOST, "pending", {"open_fields": {"parent_stream_id": child["stream_id"]}},
                request_id="fixture", nonce="fixture",
            )
            request = close_request(provider)
            preview = await socket.rpc({**request, "dry_run": True})
            actual = await socket.rpc(request)
            assert actual["failed"] and actual["seats"] == preview["seats"], actual
            assert {row["stream_id"]: row["code"] for row in actual["seats"]} == {
                child["stream_id"]: "close_pending_spawn", parent["stream_id"]: "account_close_descendant_failed",
            }
            assert not native.closed
            row = await daemon.store.fetch_session(HOST, "unmoved-child")
            assert row["parent_stream_id"] == survivor["parent_stream_id"]
            assert await daemon.store.release_stream_id_fenced(HOST, "pending", "fixture")
            result = await socket.rpc(request)
            assert not result["failed"] and native.closed == ["blocked-child", "parent"], result

    asyncio.run(run())


def test_close_seats_refuses_an_unprivileged_agent(daemon, tmp_path):
    async def run():
        async with account_daemon(daemon, tmp_path) as (_runtime, native):
            token, stream = await issue_seat(daemon)
            async with connected(daemon) as (agent, _, _):
                result = await agent.rpc({**close_request("codex"), **agent_request(token, stream)})
            assert result["error_code"] == "account_control_unauthorized", result
            assert not native.closed

    asyncio.run(run())


@pytest.mark.parametrize("cause", ["blocked", "ceiling", "meter"])
def test_agent_input_refusals_and_authority_exceptions(daemon, tmp_path, cause):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            provider = "claude"
            primary, primary_token = await bound_seat(daemon, runtime, "front-desk", provider, "primary")
            advisor, advisor_token = await bound_seat(daemon, runtime, "advisor", provider, "primary")
            target, token = await bound_seat(daemon, runtime, "target", provider, "restricted")
            await set_composite(daemon, primary, advisor)
            native.live.update({"front-desk", "advisor", "target"})
            await restrict(socket, runtime, provider, at_ceiling=cause != "blocked", reading_available=cause != "meter")
            request = {"type": "send", "stream_id": target["stream_id"], "message": "Fixture agent input"}
            counts = []
            async with connected(daemon) as (agent, _, _):
                caller_token, caller = await issue_seat(daemon)
                for number in (1, 2, 2, 3, 4):
                    reply = await agent.rpc({
                        **request, **agent_request(caller_token, caller), "request_id": f"input-{number}",
                    })
                    assert reply.get("error_code") == {
                        "blocked": "pool_blocked", "ceiling": "pool_at_cap", "meter": "pool_usage_unknown",
                    }[cause], reply
                    assert "Ask the primary for an exception" in reply["error"]
                    counts.append(sum(row["kind"] == INPUT_REFUSED for row in await notices(daemon)))
            assert not native.pastes
            assert counts == ([0, 0, 0, 0, 0] if cause == "meter" else [0, 0, 0, 1, 1])
            request["type"] = "tell"
            result = await socket.rpc(request)
            assert result.get("delivery_status") == "delivered", result
            for sender_token, sender, recipient in (
                (primary_token, primary, target), (advisor_token, advisor, target), (token, target, primary),
            ):
                async with connected(daemon) as (agent, _, _):
                    result = await agent.rpc({
                        **request, **agent_request(sender_token, sender["stream_id"]),
                        "stream_id": recipient["stream_id"], "message": f"Fixture input from {sender['stream_id']}",
                    })
                    assert result.get("delivery_status") == "delivered", result
            assert len(native.pastes) == 4

    asyncio.run(run())


def test_exempt_close_skip_and_limit_alert_use_durable_revision_keys(daemon, tmp_path):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            primary, _ = await bound_seat(daemon, runtime, "front-desk", "claude", "restricted")
            await set_composite(daemon, primary)
            await restrict(socket, runtime, "claude")
            for _ in range(2):
                response = await socket.rpc(close_request("claude"))
                assert response["seats"][0]["outcome"] == "exempt", response
            assert not native.closed
            assert [row["recipient_stream_id"] for row in await notices(daemon) if row["kind"] == EXEMPT] == [
                primary["stream_id"],
            ]

            await restrict(socket, runtime, "codex", at_ceiling=True)
            runtime.cap_monitor.attach(runtime.outbound)
            for _ in range(2):
                await runtime.cap_monitor.tick()
            account = await runtime.run(lambda a: a.select(host=HOST, provider="codex", alias="restricted"))
            now = runtime.clock() + 1
            runtime.clock = lambda: now
            reading = observation(account, now)
            reading["windows"]["weekly"].update(reset_id="new-period", reset_at=now + 1_000)
            assert await runtime.record_observation(account, reading)
            for _ in range(2):
                await runtime.cap_monitor.tick()
            response = await socket.rpc({
                "type": "account", "action": "pool-control-set", "provider": "codex",
                "pool_id": account.pool_id, "expected_revision": 1, "operation_id": "limit-second-revision",
                "blocked": False, "stop_pct": 20, "window": "weekly",
                "reason": "Tighten fixture ceiling", "authority_ref": "fixture-revision-two",
            })
            assert response["type"] == "account.ok", response
            for _ in range(2):
                await runtime.cap_monitor.tick()
            assert [row["recipient_stream_id"] for row in await notices(daemon) if row["kind"] == LIMIT] == [
                primary["stream_id"],
            ] * 3

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_send_to_account_closed_seat_names_the_close(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native):
            account = await runtime.run(lambda accounts: accounts.select(host=HOST, provider=provider, alias="restricted"))
            await daemon.store.open_session(HOST, "target", provider=provider, account_binding=account.public())
            await daemon.store.mark_closed(HOST, "target", close_kind="account_control", reason="Fixture close",
                                           closed_at="2026-12-07T00:00:00Z", pane_status="pane_dead")
            token, sender = await issue_seat(daemon)
            async with connected(daemon) as (agent, _, _):
                reply = await agent.rpc({
                    **agent_request(token, sender), "type": "send", "stream_id": f"{HOST}:target",
                    "message": "Fixture agent input",
                })
            assert reply.get("error_code") == "seat_closed_by_account_control", reply
            assert not native.pastes

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("cause", ["blocked", "ceiling", "meter"])
def test_third_verified_spawn_refusal_alerts_once(daemon, tmp_path, provider, cause):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            token, sender = await issue_seat(daemon)
            primary, _ = await bound_seat(daemon, runtime, "front-desk", provider, "primary")
            await set_composite(daemon, primary)
            await restrict(socket, runtime, provider, at_ceiling=cause != "blocked", reading_available=cause != "meter")
            refusals = []
            async with connected(daemon) as (agent, _, _):
                for attempt in (1, 2, 2, 3, 4):
                    reply = await agent.rpc({
                        **agent_request(token, sender), **spawn_request(provider), "request_id": f"attempt-{attempt}",
                        "parent_stream_id": sender, "role": "worker", "objective": "Exercise fixture admission",
                    })
                    assert reply.get("error_code") == {
                        "blocked": "account_pool_blocked", "ceiling": "account_pool_cap_reached",
                        "meter": "account_pool_meter_unavailable",
                    }[cause], reply
                    assert "Use an allowed account." in reply["error"]
                    refusals.append(len(await notices(daemon)))
            assert native.created == 0 and not native.staged and not native.pretrusted
            assert refusals == ([0, 0, 0, 0, 0] if cause == "meter" else [0, 0, 0, 1, 1])
            if cause != "meter":
                assert (await notices(daemon))[0]["recipient_stream_id"] == primary["stream_id"]

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("source_role", ["primary", "advisor"])
@pytest.mark.parametrize("at_ceiling", [False, True], ids=["blocked", "ceiling"])
def test_bound_seat_handoff_keeps_account_and_alerts(daemon, tmp_path, provider, source_role, at_ceiling):
    async def run():
        import thread_registry
        await daemon.store.submit(thread_registry.initialize)
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            primary, primary_token = await bound_seat(
                daemon, runtime, "front-desk", provider, "restricted" if source_role == "primary" else "primary",
            )
            advisor, advisor_token = await bound_seat(
                daemon, runtime, "advisor", provider, "restricted" if source_role == "advisor" else "primary",
            )
            await set_composite(daemon, primary, advisor)
            source, token = (primary, primary_token) if source_role == "primary" else (advisor, advisor_token)
            await restrict(socket, runtime, provider, at_ceiling=at_ceiling)
            before = len(await notices(daemon))
            async with connected(daemon) as (agent, _, _):
                reply = await agent.rpc({
                    **agent_request(token, source["stream_id"]), "type": "spawn", "host": HOST,
                    "provider": provider, "handoff": True, "handoff_from_stream_id": source["stream_id"],
                    "initial_prompt": "Continue the fixture assignment.",
                })
            assert reply["type"] == "spawn.ok", (reply, native.created)
            assert native.created == 1
            successor = await daemon.store.fetch_session(*reply["stream_id"].split(":", 1))
            assert successor["account_binding"]["alias"] == "restricted"
            # An unclaimed exempt alert for a handed-off primary follows it to the successor generation.
            expected = successor if source_role == "primary" else primary
            alerts = await daemon.store.submit(lambda conn: [tuple(row) for row in conn.execute(
                "SELECT kind, recipient_stream_id, json_extract(metadata,'$.recipient_generation') "
                "FROM v2_outbound_notices ORDER BY rowid")])
            assert alerts[before:] == (
                [] if at_ceiling else [(EXEMPT, expected["stream_id"], expected["session_generation"])]
            )

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("at_ceiling", [False, True], ids=["blocked", "ceiling"])
def test_operator_omitted_account_uses_existing_refusal(daemon, tmp_path, provider, at_ceiling):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            await runtime.run(lambda accounts: accounts.set_default(host=HOST, provider=provider, alias="restricted"))
            await restrict(socket, runtime, provider, at_ceiling=at_ceiling)
            request = spawn_request(provider)
            del request["account"]
            reply = await socket.rpc(request)
            cause = "account_pool_cap_reached" if at_ceiling else "account_pool_blocked"
            assert reply.get("error_code") == cause, reply
            assert "Use an allowed account." in reply["error"]
            status = await socket.rpc({"type": "account", "action": "status", "provider": provider, "account": "restricted"})
            assert [row["pool_ineligible"] for row in status["accounts"] if row["active"]] == [cause]
            await daemon.store.set_spawn_admission_hold(HOST, held_until=runtime.clock() + 60, reason="fixture hold")
            held = await socket.rpc(spawn_request(provider))
            assert held.get("error_code") == "spawn_frozen", held
            assert native.created == 0 and not native.staged and not native.pretrusted

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("blocked", [False, True], ids=["eligible", "blocked"])
def test_pending_native_launch_rechecks_an_existing_admission_receipt(daemon, tmp_path, provider, blocked):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            account = await runtime.run(lambda accounts: accounts.select(host=HOST, provider=provider, alias="restricted"))
            name, request_id, nonce = "pending-native", "fixture-retained", "fixture-nonce"
            row = {"provider": provider, "session_generation": "retained-generation", "account_binding": account.public()}
            await runtime.admit_launch({**row, "host": HOST, "stream_id": f"{HOST}:{name}"})
            assert await daemon.store.reserve_stream_id(HOST, name, ttl_s=30, request_id=request_id, nonce=nonce)
            assert await daemon.store.record_spawn_intent(
                HOST, name, {"open_fields": row, "brief": ""}, request_id=request_id, nonce=nonce,
            )
            if blocked:
                await restrict(socket, runtime, provider)

            async def launch_pending():
                return await daemon.spawnctl._spawn_fenced(
                    HOST, name, request_id, "fixture-command", "", "READY", {"ready_marker": "READY"},
                    [False], [False], row, {"resolved_launch_tuple": {"provider": provider}}, native,
                    {"state": "not_requested"}, nonce,
                )

            if blocked:
                with pytest.raises(VerbError, match="Use an allowed account") as refused:
                    await launch_pending()
                assert refused.value.code == "account_pool_blocked"
                assert native.created == 0
                assert await daemon.store.fetch_session(HOST, name) is None
            else:
                assert (await launch_pending())["type"] == "spawn.ok"
                assert native.created == 1

    asyncio.run(run())


async def retained_chat(server, runtime, tmp_path, provider, name):
    account = await runtime.run(lambda a: a.select(host=HOST, provider=provider, alias="restricted"))
    native_id, generation = str(uuid4()), uuid4().hex
    cwd = str(tmp_path.resolve())
    if provider == "claude":
        transcript = Path(account.transcript_root, launch.slugify_cwd(cwd), f"{native_id}.jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"sessionId": native_id, "cwd": cwd}) + "\n")
        fields = {"claude_session_id": native_id}
    else:
        transcript = Path(account.transcript_root, "2026", "12", "07", f"rollout-2026-12-07T00-00-00-{native_id}.jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": native_id, "cwd": cwd}}) + "\n")
        info = transcript.stat()
        fields = {"pane_pid": "41", "observer_binding": {"executable": account.executable}}
    row, _ = await bound_seat(server, runtime, name, provider, "restricted", session_generation=generation, **fields)
    if provider == "codex":
        assert await server.store.bind_observer_transcript(
            row["stream_id"], generation=generation, pane_pid="41", expected=row["observer_binding"],
            transcript={"provider": provider, "session_id": native_id, "path": str(transcript),
                        "file_id": [info.st_dev, info.st_ino]},
        )
    await server.store.mark_closed(HOST, name, closed_at="2026-12-07T00:00:00Z", pane_status="pane_dead")
    return row, native_id


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("at_ceiling", [False, True], ids=["blocked", "ceiling"])
@pytest.mark.parametrize("request_v2", [False, True], ids=["ready-reply", "starting-reply"])
def test_direct_operator_resume_admits_retained_account(daemon, tmp_path, provider, at_ceiling, request_v2):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            old, native_id = await retained_chat(daemon, runtime, tmp_path, provider, "retained")
            await restrict(socket, runtime, provider, at_ceiling=at_ceiling)
            request = spawn_request(provider) if request_v2 else {"type": "spawn", "host": HOST, "provider": provider}
            request.pop("account", None)
            reply = await socket.rpc({**request, "resume_session_id": native_id})
            assert reply["type"] == "spawn.ok", (reply, native.created)
            assert reply["state"] == ("starting" if request_v2 else "ready")
            assert "_account_resume_source" not in reply["session"]
            assert native.created == 1 and reply["stream_id"] == old["stream_id"]
            row = await daemon.store.fetch_session(HOST, "retained")
            assert row["account_binding"]["alias"] == "restricted"
            assert row["session_generation"] != old["session_generation"]

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("at_ceiling", [False, True], ids=["blocked", "ceiling"])
def test_nondirect_and_unbound_continuity_launches_are_refused(daemon, tmp_path, provider, at_ceiling):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            seat, token = await bound_seat(daemon, runtime, "ordinary-worker", provider, "restricted")
            _, native_id = await retained_chat(daemon, runtime, tmp_path, provider, "retained")
            await runtime.run(lambda accounts: accounts.set_default(host=HOST, provider=provider, alias="restricted"))
            await restrict(socket, runtime, provider, at_ceiling=at_ceiling)
            code = "account_pool_cap_reached" if at_ceiling else "account_pool_blocked"
            basic = {"type": "spawn", "host": HOST, "provider": provider}
            resume = {**basic, "resume_session_id": native_id}
            mixed = await socket.rpc({
                **basic, **agent_request(token, seat["stream_id"]), "account": "restricted",
                "parent_stream_id": seat["stream_id"], "objective": "Fixture authentication boundary",
            })
            assert mixed.get("error_code") == code, mixed
            assert "Use an allowed account." in mixed["error"]
            async with connected(daemon) as (agent, _, _):
                for request in (resume, {
                    **basic, "handoff": True, "handoff_from_stream_id": seat["stream_id"],
                    "initial_prompt": "Continue the fixture assignment.",
                }):
                    result = await agent.rpc({**request, **agent_request(token, seat["stream_id"])})
                    assert result.get("error_code") == code, result
                    assert "Use an allowed account." in result["error"]
            for request in (basic, resume):
                with pytest.raises(VerbError) as refused:
                    await daemon.spawnctl.spawn({
                        **request, "_auth_context": {"service_authenticated": True, "service_actor": "daemon:scheduler"},
                    }, HOST)
                assert refused.value.code == code and "Use an allowed account." in str(refused.value)
            assert native.created == 0 and not native.staged and not native.pretrusted
            assert (await daemon.store.fetch_session(HOST, "retained"))["status"] == "closed"

    asyncio.run(run())


def test_bound_primary_restore_uses_the_frozen_account(daemon, tmp_path):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            source, native_id = await retained_chat(daemon, runtime, tmp_path, "claude", "front-desk")
            await set_composite(daemon, source)
            generation = uuid4().hex
            episode = {
                "stream_id": source["stream_id"], "generation": source["session_generation"],
                "provider": "claude", "model": source["effective_model"], "effort": source["effective_effort"],
                "claude_session_id": native_id, "attempt_generation": generation,
                "spawn_key": "assistant-restore:1:1",
            }
            def freeze(conn):
                with conn:
                    conn.execute(
                        "INSERT INTO v2_assistant_restore_episode "
                        "(name,stream_id,generation,expected_revision,claude_session_id,provider,model,effort,"
                        "trigger,state,last_generation,created_at,updated_at,spawn_key,attempt_generation) "
                        "VALUES (?,?,?,?,?,?,?,?,?,'spawning',?,?,?,?,?)",
                        (daemon.assistant_composite.config.name, source["stream_id"], source["session_generation"],
                         0, native_id, "claude", source["effective_model"], source["effective_effort"], "auto",
                         source["session_generation"], source["created_at"], source["created_at"],
                         episode["spawn_key"], generation),
                    )
            await daemon.store.submit(freeze)
            async def no_external_effect(*args):
                raise AssertionError("Building the restore request must be read-only")
            restore = AssistantRestore(store=daemon.store, sessions=daemon.sessions, spawnctl=daemon.spawnctl,
                                       composite=daemon.assistant_composite, local_host=HOST,
                                       auto_enabled=False, inhibit_path=tmp_path / "restore.hold",
                                       flush_composite_tells=no_external_effect, deliver_notice=no_external_effect)
            request = restore._spawn_message(episode)
            await restrict(socket, runtime, "claude")
            reply = await daemon.spawnctl.spawn(request, HOST, continuation=("claude", episode["model"], episode["effort"]))
            assert reply["type"] == "spawn.ok", (reply, native.created)
            assert native.created == 1
            row = await daemon.store.fetch_session(HOST, "front-desk")
            assert row["account_binding"]["alias"] == "restricted" and row["session_generation"] == generation

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_frozen_advisor_restore_alerts_for_restricted_account(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            primary, _ = await bound_seat(daemon, runtime, "front-desk", provider, "primary")
            advisor, _ = await bound_seat(daemon, runtime, "advisor", provider, "restricted")
            await set_composite(daemon, primary, advisor)
            await daemon.store.mark_closed(HOST, "advisor", closed_at="2026-12-07T00:00:00Z", pane_status="pane_dead")
            generation, key = uuid4().hex, "authority-restore:1:1"
            args = {
                "type": "spawn", "request_id": key, "idempotency_key": key,
                "_auth_context": {"service_authenticated": True, "service_actor": "daemon:scheduler"},
                "_session_generation": generation, "host": HOST, "provider": provider,
                "model": advisor["effective_model"], "effort": advisor["effective_effort"],
                "role": "worker", "visibility": "hidden", "parent_stream_id": primary["stream_id"],
                "initial_prompt": "Restore the fixture advisor.", "objective": "Restore the fixture authority",
                "self_close_on_completion": False, "account": "restricted",
            }
            def freeze(conn):
                with conn:
                    conn.execute(AUTHORITY_RESTORE_DDL)
                    conn.execute(
                        "INSERT INTO v2_authority_restore_episode "
                        "(stream_id,generation,state,trigger,spawn_key,attempt_generation,payload,created_at,updated_at) "
                        "VALUES (?,?,'spawning','auto',?,?,?,?,?)",
                        (advisor["stream_id"], advisor["session_generation"], key, generation, json.dumps(args),
                         runtime.clock(), runtime.clock()),
                    )
            await daemon.store.submit(freeze)
            await restrict(socket, runtime, provider)
            continuation = (provider, args["model"], args["effort"])
            # The same key, generation and launch tuple cannot authorize a changed payload.
            with pytest.raises(VerbError) as refused:
                await daemon.spawnctl.spawn({**args, "objective": "Changed objective"}, HOST,
                                            continuation=continuation)
            assert refused.value.code == "account_pool_blocked"
            assert native.created == 0 and not await notices(daemon)
            reply = await daemon.spawnctl.spawn(
                args, HOST, continuation=continuation,
            )
            assert reply["type"] == "spawn.ok" and native.created == 1, reply
            restored = await daemon.store.fetch_session(*reply["stream_id"].split(":", 1))
            assert restored["account_binding"]["alias"] == "restricted"
            assert restored["session_generation"] == generation
            assert [row["recipient_stream_id"] for row in await notices(daemon)] == [primary["stream_id"]]

    asyncio.run(run())


def test_recovery_handoff_keeps_bound_advisor_account(daemon, tmp_path):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            primary, _ = await bound_seat(daemon, runtime, "front-desk", "claude", "primary")
            advisor, _ = await bound_seat(daemon, runtime, "advisor", "claude", "restricted")
            await set_composite(daemon, primary, advisor)
            await restrict(socket, runtime, "claude")
            before = len(await notices(daemon))

            async def no_external_effect(*args):
                raise AssertionError("The isolated spawn must not call the recovery orchestrator")

            recovery = DaffRecovery(sessions=daemon.sessions, spawnctl=daemon.spawnctl, store=daemon.store,
                                    local_host=HOST, composites=lambda: {}, startup_prompt="Continue fixture work.",
                                    flush_composite_tells=no_external_effect, tell_primary=no_external_effect)
            reply = await recovery._spawn(advisor)
            assert reply["type"] == "spawn.ok", (reply, native.created)
            assert native.created == 1
            assert [row["recipient_stream_id"] for row in (await notices(daemon))[before:]] == [primary["stream_id"]]

    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_frozen_host_transfer_passes_the_shared_launch_decision(daemon, tmp_path, provider):
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            primary, _ = await bound_seat(daemon, runtime, "front-desk", provider, "restricted")
            await set_composite(daemon, primary)
            peer = "fixture-peer"
            dest = replace(binding("restricted", peer, provider), home=str(tmp_path / peer / provider))
            await runtime.run(lambda a: a.register(dest))
            target_name, command = "transfer-target", "fixture-command"

            def freeze(conn):
                with conn:
                    conn.executemany("INSERT INTO kv(k,v) VALUES (?,?)", (
                        ("event_push.target_sha", "fixture-release"),
                        ("event_push.runtime." + peer, json.dumps({
                            "sha": "fixture-release", "admitted": True, "incarnation": "fixture-instance",
                            "pid": 41, "observed_at_epoch": runtime.clock(),
                        })),
                    ))
                    conn.execute(
                        "INSERT INTO v2_host_transfers VALUES (?,?,?,?,?,?,?,?)",
                        (command, "fixture-chat:assistant", "fixture-input", "fixture-dispatch", "fixture-digest",
                         "preparing", runtime.clock() + 1000, json.dumps({
                             "state": "preparing", "command_id": command, "sources": {primary["stream_id"]: primary},
                             "binding": {"stream_id": primary["stream_id"], "generation": primary["session_generation"]},
                         })),
                    )
                    conn.execute(
                        "INSERT INTO v2_host_transfer_seats(command_id,source,source_generation,target) VALUES (?,?,?,?)",
                        (command, primary["stream_id"], primary["session_generation"], f"{peer}:{target_name}"),
                    )
            await daemon.store.submit(freeze)
            await restrict(socket, runtime, provider)
            before = len(await notices(daemon))
            msg = {"type": "spawn", "host": peer, "session_name": target_name, "provider": provider,
                   "account": "restricted", "idempotency_key": f"transfer:{command}:{target_name}",
                   "_auth_context": {"service_authenticated": True, "service_actor": "daemon:host-transfer"}}
            try:
                selected = await runtime.choose_launch(host=peer, provider=provider, model=primary["effective_model"],
                                                       effort=primary["effective_effort"], message=msg)
            except AccountError as exc:
                pytest.fail(f"Frozen transfer refused at ordinary account selection: {exc}")
            assert selected == dest and native.created == 0
            await runtime.admit_launch({
                "host": peer, "stream_id": f"{peer}:{target_name}", "session_generation": "fixture-transfer",
                "account_binding": selected.public(),
            }, message=msg, new_effect=True)
            assert [(row["kind"], row["recipient_stream_id"]) for row in (await notices(daemon))[before:]] == [
                (EXEMPT, primary["stream_id"]),
            ]

    asyncio.run(run())
