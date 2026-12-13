"""Deploy admission uses durable recovery meaning, not historical row states."""
from contextlib import closing
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

import qualification_admission

from account_store import AccountStore
from account_repin_state import EFFECT, causes, generation_intents, resolved
from deploy.coordinated import Invalid
from deploy.coordinated_runtime import Runtime
from provider_cli_fixtures import release_pair
from provider_cli_pin import digest
from provider_cli_maintenance import PREFIX, scope
from store import SPAWN_ADMISSION_HOLD_DDL
from test_account_rotation import binding
from test_plain_release import preimage_rig, rig  # noqa: F401


@pytest.fixture
def history(tmp_path):
    database = tmp_path / "accounts.db"
    conn = sqlite3.connect(database)
    conn.row_factory = sqlite3.Row
    ledger = AccountStore(conn, {"enabled": True})
    conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute(SPAWN_ADMISSION_HOLD_DDL)
    pin = release_pair()
    conn.executemany("INSERT INTO kv VALUES (?,?)", [
        ("provider_cli.release_pin", json.dumps(pin)), ("provider_cli.pin_initialized", "1")])

    def save(key, state, data):
        conn.execute("INSERT OR REPLACE INTO v2_account_recovery VALUES (?,?,?)", (key, state, json.dumps(data)))

    save("provider-cli-pin:fixture", "done", {"operation_id": "fixture", "pin": pin, "digest": digest(pin)})
    conn.commit()
    for host in ("host-a", "host-b", "host-c"):
        for provider in ("codex", "claude"):
            for alias in ("primary", "spare"):
                ledger.register(binding(alias, host, provider))
            ledger.set_default(host=host, provider=provider, alias="primary")
    # Production refusal shape: ten cleared maintenance receipts, two historical
    # ready receipts without a live slot, and four resolved parked repins.
    for i in range(12):
        save(f"provider-cli-maintenance:host-a:old-{i}", "cleared" if i < 10 else "ready",
             {"state": "cleared" if i < 10 else "ready", "arguments": {"maintenance_id": f"old-{i}"}})
    parked = []
    for i in range(4):
        arguments = {"host": "host-a", "provider": "codex", "account": "primary", "operation_id": f"old-{i}"}
        key = f"repin:host-a:codex:primary:old-{i}"
        save(key, "parked", {"arguments": arguments, "status": "parked", "park_reason": "provider_timeout"})
        save(EFFECT + key, "done", {"disposition": "sealed_non_split", "arguments_digest": digest(arguments),
            "host_seal": {"state": "sealed", "worker_quiescent": True,
                          "arguments_digest": digest(arguments), "successor_absent": True}})
        parked.append(key)
    conn.commit()
    runtime = Runtime.__new__(Runtime)
    yield runtime, ledger, database, save, parked
    conn.close()


def test_snapshot_accepts_actual_16_row_history_without_rewriting_it(history):
    runtime, ledger, database, _, parked = history
    assert ledger.conn.execute("SELECT count(*) FROM v2_account_recovery WHERE state NOT IN ('done','idle')").fetchone()[0] == 16
    assert all(resolved(ledger, key) for key in parked)
    cell = {"host": "host-a", "provider": "codex", "account": "primary"}
    assert causes(ledger, cell) == [] and generation_intents(ledger, cell) == {}
    before = list(ledger.conn.iterdump())
    snapshot = runtime.account_snapshot(ledger.policy, database)
    assert len(snapshot["bindings"]) == 12 and len(snapshot["defaults"]) == 6
    assert before == list(ledger.conn.iterdump())


@pytest.mark.parametrize("live", ["unresolved-repin", "generation-intent", "unregistered-intent",
                                  "ready-slot", "settling-slot", "corrupt-slot", "hold"])
def test_snapshot_still_refuses_one_live_operation(history, live):
    runtime, ledger, database, save, parked = history
    if live == "unresolved-repin":
        ledger.conn.execute("DELETE FROM v2_account_recovery WHERE binding_key=?", (EFFECT + parked[0],))
    elif live in {"generation-intent", "unregistered-intent"}:
        account = "primary" if live == "generation-intent" else "not-enrolled"
        arguments = {"host": "host-a", "provider": "codex", "account": account, "operation_id": "live"}
        save(f"account-mutation:host-a:codex:{account}:live", "pending", {"arguments": arguments, "status": "pending"})
    elif live.endswith("slot"):
        account = binding()
        value = {"binding": account.public(), "scope": scope(account), "arguments": {"maintenance_id": "live"},
                 "sessions": [], "hold": {}, "state": "settling" if live == "settling-slot" else "ready"}
        if live == "corrupt-slot":
            value["scope"] = "invalid"
        ledger.conn.execute("INSERT INTO kv VALUES (?,?)", (PREFIX + account.host, json.dumps(value)))
    else:
        ledger.conn.execute("INSERT INTO v2_spawn_admission_hold(host,held_until,reason,set_at) VALUES (?,?,?,?)", ("host-a", time.time() + 600, "live", time.time()))
    ledger.conn.commit()
    before = list(ledger.conn.iterdump())
    with pytest.raises(Invalid, match="account|maintenance"):
        runtime.account_snapshot(ledger.policy, database)
    assert before == list(ledger.conn.iterdump())


def test_snapshot_allows_expired_hold(history):
    runtime, ledger, database, _, _ = history
    ledger.conn.execute("INSERT INTO v2_spawn_admission_hold(host,held_until,reason,set_at) VALUES (?,?,?,?)", ("host-a", time.time() - 1, "expired", 1))
    ledger.conn.commit()
    assert runtime.account_snapshot(ledger.policy, database)["pin"] == release_pair()


@pytest.mark.parametrize(("phase", "included", "blocked"), [
    ("rollback", False, False),
    ("rollback", True, True),
    ("testing", False, True),
])
def test_snapshot_only_accepts_an_owned_rollback_hold_outside_scope(history, phase, included, blocked):
    runtime, ledger, database, _, _ = history
    host, seal = "host-a", "a" * 64
    hold = {"host": host, "held_until": qualification_admission.HOLD_UNTIL,
            "reason": qualification_admission.HOLD_PREFIX + seal, "set_at": 1}
    with ledger.conn:
        ledger.conn.execute("INSERT INTO v2_spawn_admission_hold(host, held_until, reason, set_at) VALUES (?, ?, ?, ?)", tuple(hold.values()))
        ledger.conn.execute("INSERT INTO kv VALUES (?, ?)", (qualification_admission.RECORD,
                            json.dumps({"hold": hold, "seal": seal, "phase": phase})))
    scope = {"included_hosts": [host if included else "host-b"]}
    if blocked:
        with pytest.raises(Invalid, match="active provider maintenance"):
            runtime.account_snapshot(ledger.policy, database, scope=scope)
    else:
        assert runtime.account_snapshot(ledger.policy, database, scope=scope)["pin"] == release_pair()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS lsof readback")
def test_helper_releases_its_ledger_handle_before_stopped_clone(rig, history, tmp_path, monkeypatch):
    from deploy import helper_release as helper

    _, ledger, _, _, _ = history
    env, rt, fixture, shas, _, calls = preimage_rig(rig, tmp_path)
    plist = plistlib.loads(Path(calls["bootstrap"][2]).read_bytes())
    database = Path(plist["ProgramArguments"][-1])
    database.parent.mkdir()
    with closing(sqlite3.connect(database)) as target:
        ledger.conn.backup(target)
    env["FIXTURE_HELPER_PARENT"] = str(os.getpid())
    for name in ("HOME", "PATH"):
        monkeypatch.setenv(name, env[name])
    for name, value in env.items():
        if name.startswith(("FIXTURE_", "PENTACLE_RELEASE_")):
            monkeypatch.setenv(name, value)

    policy = tmp_path / "fixture-policy.json"
    policy.write_text(json.dumps({"enabled": True, "managed_hosts": ["host-a"], "executors": {
        "host-a": {"script": str(rt / helper.cr.HELPER), "python": sys.executable},
    }}))
    machines = tmp_path / "fixture-machines.json"
    machines.write_text(json.dumps({"machines": [{"name": "host-a"}]}))
    installer = helper.cr.load_installer(helper.SERVICE.parents[1])
    monkeypatch.setattr(helper, "environment", lambda label: (policy, machines, database))
    monkeypatch.setattr(helper, "run", lambda *args: SimpleNamespace(stdout=shas["target"]))
    monkeypatch.setattr(helper.cr, "code_identity_at", lambda *args: "a" * 64)
    monkeypatch.setattr(helper.cr, "load_installer", lambda *args: installer)
    monkeypatch.setattr(installer, "_archive", lambda *args, **kwargs: {"archive_sha256": "b" * 64})
    monkeypatch.setattr(installer, "_remote", lambda *args, **kwargs: "")
    monkeypatch.setattr(installer, "stage_helper_source", lambda *args: str(tmp_path / "fixture-stage"))
    monkeypatch.setattr(Runtime, "_helper_proof", lambda *args: {
        "closure": {"identity": "a" * 64, "python": sys.executable}, "artifacts": [],
    })

    # Retain a reference so CPython refcounting cannot conceal a missing close.
    connections = []

    def connect(*args, **kwargs):
        connection = sqlite3.connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(helper.cr, "sqlite3", SimpleNamespace(connect=connect, Row=sqlite3.Row))
    args = SimpleNamespace(work=tmp_path / "helper-work", target=shas["target"], label="demo.daemon",
                           runtime=rt, hosts=None, command="release", dry_run=False)
    try:
        assert helper.release(args) == 0
        assert len(connections) == 1
        assert json.loads(fixture.read_text())["helper_db_readback"] == [os.getpid(), 1, "", ""]
    finally:
        for connection in connections:
            connection.close()


@pytest.mark.parametrize("cell_state", ["rolled", "rolling"])
def test_snapshot_proves_a_rolled_candidate_on_its_effective_pin_and_refuses_an_in_flight_roll(history, cell_state):
    from dataclasses import replace
    from provider_cli_upgrade import save
    runtime, ledger, database, _, _ = history
    pin = release_pair()
    candidate = {"version": "0.161.0", "artifacts": {p: {"provenance": "https://releases.example.test/codex/0.161.0",
                 "native_sha256": "c" * 64, "resource_sha256": "d" * 64} for p in ("darwin-arm64", "linux-x64")}}
    rolled = replace(binding("primary", "host-b", "codex"), generation="rolled-one", version="0.161.0",
                     executable_sha256="c" * 64, home="/private-fixture/host-b/codex/primary/rolled-one")
    ledger.register(rolled)
    save(ledger.conn, {"operation_id": "op", "provider": "codex", "state": "rolling", "base": pin["providers"]["codex"],
                       "candidate": candidate, "cells": {"host-b:primary": {"state": cell_state,
                       "candidate_generations": ["rolled-one"]}}})
    ledger.conn.commit()
    if cell_state == "rolling":
        with pytest.raises(Invalid, match="rolling"):
            runtime.account_snapshot(ledger.policy, database)
        return
    snapshot = runtime.account_snapshot(ledger.policy, database)
    assert snapshot["pin"] == pin  # the canonical manifest keeps the active pair
    proved = snapshot["binding_pins"][rolled.key]
    assert proved["revision"] == 2 and proved["providers"]["codex"] == candidate
    assert set(snapshot["binding_pins"]) == {rolled.key}
