"""Restricted account launch paths with real dispatch, auth and admission."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

import launch
from _shared.spawn_profiles import catalog
from account_runtime import AccountRuntime, load_policy
from provider_accounts import AccountError
from spawnctl import SpawnCtl
from .test_account_rotation import binding
from .test_connection_logging import (
    ScriptedSocket, connected, daemon, issue_seat, signed_hello,
)
from .test_spawn_cancel_fence_holes import ReconTmux, _drain

HOST = "fixture"
RULES = {"claude": {"restricted": "operator_new_chat"}, "codex": {"restricted": "blocked"}}


@pytest.mark.parametrize("rules", [
    None, {"unknown": {"restricted": "blocked"}}, {"claude": ["restricted"]},
    {"claude": {"../invalid": "blocked"}}, {"codex": {"restricted": "operator_new_chat"}},
    {"claude": {"restricted": "allow"}},
])
def test_invalid_launch_access_config_fails_closed(tmp_path, rules):
    path = tmp_path / "account-policy.json"
    path.write_text(json.dumps({"enabled": True, "launch_access": rules}))
    path.chmod(0o600)
    with pytest.raises(AccountError, match="account_policy_invalid"):
        load_policy(path)


class NativeBoundary(ReconTmux):
    def __init__(self):
        super().__init__()
        self.staged = []
        self.pretrusted = []

    async def stage_text(self, path, data):
        self.staged.append(path)

    async def pretrust_codex_cwd(self, cwd, **kwargs):
        self.pretrusted.append(cwd)

    async def capture(self, _name, **kwargs):
        return "READY\n❯\n⏵⏵ bypass permissions\n›\ngpt-fixture high"


async def prepare(daemon, tmp_path):
    path = tmp_path / "account-policy.json"
    path.write_text(json.dumps({"enabled": True, "launch_access": RULES}))
    path.chmod(0o600)
    policy = load_policy(path)
    path.unlink()
    tmux = NativeBoundary()
    daemon.sessions.tmux = tmux
    ctl = SpawnCtl(daemon.store, daemon.sessions, tmux=tmux,
                   machine=launch.local_machine(HOST, cwd=str(tmp_path)))
    daemon.spawnctl = ctl
    runtime = AccountRuntime(daemon.store, daemon.sessions, policy=policy)
    runtime.attach(daemon, ctl, SimpleNamespace())
    for provider in ("claude", "codex"):
        for alias in ("primary", "restricted"):
            account = replace(binding(alias, HOST, provider), home=str(tmp_path / provider / alias))
            await runtime.run(lambda accounts: accounts.register(account))
        await runtime.run(lambda accounts: accounts.set_default(
            host=HOST, provider=provider, alias="primary",
        ))
    return runtime, ctl, tmux


def spawn_request(provider, alias="restricted"):
    spawn_catalog = catalog()
    model, effort = spawn_catalog["profiles"]["desktop_manual"][provider]
    return {
        "type": "spawn", "schema": "SpawnRequestV2", "host": HOST,
        "provider": provider, "model": model, "effort": effort,
        "spawn_profile": "desktop_manual", "catalog_version": spawn_catalog["catalog_version"],
        "resolution_source": "profile_default", "account": alias,
    }


@pytest.mark.parametrize(("provider", "actor"), [
    ("claude", "fleet"), ("codex", "fleet"), ("codex", "operator"),
])
def test_ordinary_spawn_refuses_restricted_account(daemon, tmp_path, provider, actor):
    async def run():
        _runtime, ctl, tmux = await prepare(daemon, tmp_path)
        request = spawn_request(provider)
        if actor == "fleet":
            token, stream_id = await issue_seat(daemon)
            request.update(from_stream_id=stream_id, stream_token=token, parent_stream_id=stream_id,
                           role="worker", objective="Check the fixture account")
        address = "198.51.100.20" if actor == "operator" else "127.0.0.1"
        async with connected(daemon, ScriptedSocket(address)) as (socket, welcome, _):
            if actor == "operator":
                _, hello = signed_hello(daemon, welcome)
                assert (await socket.rpc(hello))["type"] == "ready"
            reply = await socket.rpc(request)
            try:
                assert reply["type"] == "spawn.error" and reply.get("error_code") == "account_launch_restricted", (
                    reply["type"], reply.get("error_code"), tmux.created,
                )
                assert tmux.created == 0 and not tmux.staged and not tmux.pretrusted
            finally:
                await _drain(ctl)

    asyncio.run(run())


def test_ordinary_spawn_admits_unrestricted_account(daemon, tmp_path):
    async def run():
        _runtime, ctl, tmux = await prepare(daemon, tmp_path)
        async with connected(daemon, ScriptedSocket("198.51.100.20")) as (socket, welcome, _):
            _, hello = signed_hello(daemon, welcome)
            assert (await socket.rpc(hello))["type"] == "ready"
            reply = await socket.rpc(spawn_request("claude", "primary"))
            assert reply["type"] == "spawn.ok", reply
            assert tmux.created == 1
            row = await daemon.store.fetch_session(*reply["stream_id"].split(":", 1))
            assert row["account_binding"]["alias"] == "primary"
            await _drain(ctl)

    asyncio.run(run())


def test_manual_launch_projects_access_and_binds_qualified_origin(daemon, tmp_path):
    async def run():
        runtime, ctl, tmux = await prepare(daemon, tmp_path)
        async with connected(daemon, ScriptedSocket("198.51.100.20")) as (socket, welcome, _):
            _, hello = signed_hello(daemon, welcome)
            assert (await socket.rpc(hello))["type"] == "ready"
            inventory = await socket.rpc({"type": "account", "action": "status"})
            restricted = {item["provider"]: item["launch_access"] for item in inventory["accounts"]
                          if item["alias"] == "restricted"}
            assert restricted == {"claude": "operator_new_chat", "codex": "blocked"}
            assert all("launch_access" not in item for item in inventory["accounts"] if item["alias"] == "primary")

            voice = {**spawn_request("claude"), "idempotency_key": "voice:fixture",
                     "objective": "Open a fixture chat", "_operator_new_chat": True}
            assert (await socket.rpc(voice))["error_code"] == "account_launch_restricted"
            assert not tmux.staged and tmux.created == 0

            denied = {**spawn_request("codex"), "type": "spawn.manual"}
            assert (await socket.rpc(denied))["error_code"] == "account_launch_restricted"
            assert tmux.created == 0

            manual = {**spawn_request("claude"), "type": "spawn.manual", "idempotency_key": "manual-fixture"}
            reply = await socket.rpc(manual)
            assert reply["type"] == "spawn.ok", reply
            await _drain(ctl)
            stream = reply["stream_id"]
            row = await daemon.store.fetch_session(*stream.split(":", 1))
            assert row["account_binding"]["alias"] == "restricted"
            assert row["account_binding"]["provider"] == "claude"
            assert row["account_binding"]["host"] == HOST
            key = f"provider_cli.admission:{stream}:{row['session_generation']}"
            receipt = await runtime.run(lambda accounts: accounts.conn.execute(
                "SELECT v FROM kv WHERE k=?", (key,),
            ).fetchone())
            assert json.loads(receipt[0])["launch_origin"] == "operator_new_chat"
            assert json.loads(receipt[0])["binding_key"] == binding("restricted", HOST, "claude").key
            replay = await socket.rpc(manual)
            assert replay["stream_id"] == stream
            assert tmux.created == 1

    asyncio.run(run())


@pytest.mark.parametrize("signed", [False, True])
def test_manual_route_refuses_seat_identity(daemon, tmp_path, signed):
    async def run():
        _runtime, _ctl, tmux = await prepare(daemon, tmp_path)
        token, stream_id = await issue_seat(daemon)
        request = {**spawn_request("claude"), "type": "spawn.manual", "stream_token": token}
        async with connected(daemon, ScriptedSocket("198.51.100.20" if signed else "127.0.0.1")) as (socket, welcome, _):
            if signed:
                _, hello = signed_hello(daemon, welcome)
                assert (await socket.rpc(hello))["type"] == "ready"
            reply = await socket.rpc(request)
            assert reply["error_code"] == "manual_spawn_operator_required", reply
            inventory = await socket.rpc({"type": "account", "action": "status",
                                          "stream_token": token, "from_stream_id": stream_id})
            assert all(item["launch_access"] == "blocked" for item in inventory["accounts"]
                       if item["alias"] == "restricted")
            assert tmux.created == 0

    asyncio.run(run())


def test_default_restrictions_and_held_operator_cell(daemon, tmp_path):
    async def run():
        runtime, _ctl, tmux = await prepare(daemon, tmp_path)
        for provider in ("claude", "codex"):
            await runtime.run(lambda accounts: accounts.set_default(
                host=HOST, provider=provider, alias="restricted",
            ))
        async with connected(daemon, ScriptedSocket("198.51.100.20")) as (socket, welcome, _):
            _, hello = signed_hello(daemon, welcome)
            assert (await socket.rpc(hello))["type"] == "ready"
            for provider in ("claude", "codex"):
                request = spawn_request(provider)
                del request["account"]
                assert (await socket.rpc(request))["error_code"] == "account_launch_restricted"
            await daemon.store.set_spawn_admission_hold(HOST, held_until=runtime.clock()+60, reason="fixture")
            response = await socket.rpc({"type": "account", "action": "status"})
            assert all(item["launch_access"] == "blocked" for item in response["accounts"]
                       if item["alias"] == "restricted")
            reply = await socket.rpc({**spawn_request("claude"), "type": "spawn.manual"})
            assert reply["error_code"] == "spawn_frozen", reply
            assert tmux.created == 0

    asyncio.run(run())


def test_retained_native_resume_requires_new_admission(daemon, tmp_path):
    async def run():
        runtime, _ctl, tmux = await prepare(daemon, tmp_path)
        account = await runtime.run(lambda accounts: accounts.select(host=HOST, provider="claude", alias="restricted"))
        native_id = str(uuid4())
        cwd = str(tmp_path.resolve())
        transcript = Path(account.transcript_root, launch.slugify_cwd(cwd), f"{native_id}.jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"sessionId": native_id, "cwd": cwd}) + "\n")
        await daemon.store.open_session(HOST, "existing", provider="claude", claude_session_id=native_id,
                                       session_generation="previous-generation", account_binding=account.public())
        await daemon.store.mark_closed(HOST, "existing", closed_at="2026-01-01T00:00:00Z", pane_status="pane_dead")
        async with connected(daemon, ScriptedSocket("198.51.100.20")) as (socket, welcome, _):
            _, hello = signed_hello(daemon, welcome)
            assert (await socket.rpc(hello))["type"] == "ready"
            request = spawn_request("claude")
            del request["account"]
            reply = await socket.rpc({**request, "resume_session_id": native_id})
            assert reply["error_code"] == "account_launch_restricted", reply
            assert tmux.created == 0 and not tmux.staged
            retained = await daemon.store.fetch_session(HOST, "existing")
            assert retained["status"] == "closed" and retained["session_generation"] == "previous-generation"

    asyncio.run(run())


@pytest.mark.parametrize("alias", ["primary", "restricted"])
def test_final_admission_does_not_reuse_old_receipt_for_new_effect(daemon, tmp_path, alias):
    from sessions import VerbError

    async def run():
        runtime, ctl, tmux = await prepare(daemon, tmp_path)
        account = await runtime.run(lambda accounts: accounts.select(host=HOST, provider="claude", alias=alias))
        name, request_id, nonce = "retained", "retained-fixture", "fixture-nonce"
        row = {"provider": "claude", "session_generation": "generation", "account_binding": account.public()}
        old_key = f"provider_cli.admission:{HOST}:{name}:generation"
        old_receipt = json.dumps({"mode": "pre_enforcement", "mode_epoch": "old", "binding_key": account.key})
        def seed(accounts):
            accounts.conn.execute("INSERT INTO kv VALUES (?,?)", (old_key, old_receipt))
            accounts.conn.commit()
        await runtime.run(seed)
        assert await daemon.store.reserve_stream_id(HOST, name, ttl_s=30, request_id=request_id, nonce=nonce)
        assert await daemon.store.record_spawn_intent(HOST, name, {"open_fields": row, "brief": ""},
                                                       request_id=request_id, nonce=nonce)
        async def launch_pending():
            return await ctl._spawn_fenced(
                HOST, name, request_id, "fixture-command", "", "READY", {"ready_marker": "READY"},
                [False], [False], row, {"resolved_launch_tuple": {"provider": "claude"}}, tmux,
                {"state": "not_requested"}, nonce,
            )
        if alias == "restricted":
            with pytest.raises(VerbError) as refused:
                await launch_pending()
            assert refused.value.code == "account_launch_restricted"
            assert tmux.created == 0
            assert await daemon.store.fetch_session(HOST, name) is None
        else:
            assert (await launch_pending())["type"] == "spawn.ok"
            assert tmux.created == 1

    asyncio.run(run())
