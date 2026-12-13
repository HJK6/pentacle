"""Exercise satellite's spawn and account fences on the same durable hold."""
import asyncio
import json
import os

import pytest

from account_runtime import AccountRuntime
import qualification_admission
from provider_accounts import AccountError
from provider_cli_fixtures import seed_pin
from sessions import Sessions, VerbError
from main import assemble_sessions
from spawnctl import SpawnCtl
from store import Store
from test_account_rotation import binding
from test_provider_cli_pin import artifact_executor


async def set_qualification(store, host, phase, *, cells=None):
    """Seed the admission record used by the daemon's retained read path."""
    seal = "a" * 64
    hold = {
        "host": host, "held_until": qualification_admission.HOLD_UNTIL,
        "reason": qualification_admission.HOLD_PREFIX + seal, "set_at": 1,
    }
    state = {
        "seal": seal, "phase": phase, "pid": os.getpid(), "expires_at": 4070908800,
        "hold": hold, "cells": cells or {},
    }

    def seed(conn):
        with conn:
            conn.execute("INSERT OR REPLACE INTO v2_spawn_admission_hold(host, held_until, reason, set_at) VALUES (?, ?, ?, ?)",
                         tuple(hold[key] for key in ("host", "held_until", "reason", "set_at")))
            conn.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)",
                         (qualification_admission.RECORD, json.dumps(state)))

    await store.submit(seed)


def test_only_owned_qualification_requests_cross_both_fences(tmp_path):
    async def exercise():
        database = str(tmp_path / "admission.db")
        store = Store(database)
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="satellite")
            spawner = SpawnCtl(store, sessions, tmux=object())
            runtime = AccountRuntime(store, sessions, policy={"enabled": True})
            account = binding(host="satellite", alias="ours")
            await runtime.run(lambda ledger: ledger.register(account))
            await seed_pin(runtime)
            await artifact_executor(runtime)

            key = "0123456789abcdef" * 2
            approved = qualification_admission.smoke_request("satellite", key, "codex", "prompted", "gpt-6-luna", "low")
            message = {**approved, "request_id": "fixture-owned", "catalog_version": "fixture-catalog",
                       "_auth_context": {"operator_authenticated": True}}
            cell = {"request": approved, "binding": account.public()}
            row = {"stream_id": "satellite:" + approved["session_name"], "session_generation": "one",
                   "account_binding": account.public()}
            await set_qualification(store, "satellite", "fenced")
            with pytest.raises(VerbError, match="frozen"):
                await spawner._spawn_impl({"type": "spawn", "host": "satellite", "session_name": "unrelated",
                                          "command": "/bin/false"}, "satellite")
            await set_qualification(store, "satellite", "testing", cells={key: cell})

            async def claim(payload):
                return await store.atomic_claim_or_replay("satellite", approved["session_name"], ttl_s=10,
                    request_id=payload["request_id"], idempotency_key=key, request_payload_hash="owned",
                    refuse_if_held=True, qualification_message=payload)

            assert (await claim({**message, "initial_prompt": "unrelated"}))["status"] == "frozen"
            assert (await claim({**message, "_auth_context": {}}))["status"] == "frozen"
            with pytest.raises(AccountError, match="provider_cli_pin_unavailable") as refused:
                await runtime.admit_launch(row, message=message)
            assert refused.value.context["reason"] == "admission_hold"
            assert (await claim(message))["status"] == "claimed"
            with pytest.raises(AccountError, match="provider_cli_pin_unavailable"):
                await runtime.admit_launch(row, message={**message, "request_id": "different"})
            await runtime.admit_launch(row, message=message)
            assert (await claim(message))["status"] == "replay"
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_account_session_bindings WHERE stream_id=?", (row["stream_id"],)
            ).fetchone()[0]) == 1
            await set_qualification(store, "satellite", "rollback")
            with pytest.raises(VerbError, match="frozen"):
                await spawner._spawn_impl({"type": "spawn", "host": "satellite", "session_name": "after-rollback",
                                          "command": "/bin/false"}, "satellite")
            with pytest.raises(AccountError, match="provider_cli_pin_unavailable"):
                await runtime.admit_launch(row, message=message)
            assert await store.fetch_session("satellite", "after-rollback") is None
        finally:
            store.stop()

    asyncio.run(exercise())
