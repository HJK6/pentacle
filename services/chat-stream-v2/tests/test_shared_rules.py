"""Every Claude account folder has the shared rules, and a start without them says so."""
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import account_notices
from account_executor import AccountExecutor
from provider_account_host import NativeHost
from provider_cli_artifact import code_identity
from provider_cli_pin import digest

from .provider_cli_fixtures import seed_pin
from .test_connection_logging import daemon  # noqa: F401
from .test_fleet_account_controls import HOST, account_daemon, bound_seat, operator, set_composite, spawn_request

KIND = "account_shared_rules_missing"


@pytest.fixture
def user_home(tmp_path, monkeypatch):
    home = tmp_path / "user"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def shared_rules(user_home):
    path = user_home / ".claude" / "CLAUDE.md"
    path.write_text("Fixture shared rules")
    return path


def native_host(tmp_path, provider="claude", bootstrap=None):
    """The real host helper; `seen` records each login step and whether the rules were there."""
    private = tmp_path / "private"; private.mkdir(mode=0o700)
    cell = {"enabled": True, "expected_provider_id": "id-a", "profile_ref": "browser-a", "executable": "/bin/echo",
            "version": "fixture", "executable_sha256": hashlib.sha256(Path("/bin/echo").read_bytes()).hexdigest(),
            "platform": "wsl", "cwd": str(tmp_path), "bootstrap": bootstrap or {}}
    seen = []

    def login(account, *_):
        path = Path(account.home) / ("auth.json" if provider == "codex" else ".credentials.json")
        path.write_text("fake-only"); path.chmod(0o600)
        return "ok"

    def run(argv, **kwargs):
        if "Reply exactly OK" in argv:
            env = kwargs["env"]
            seen.append(("turn", os.path.lexists(Path(env.get("CLAUDE_CONFIG_DIR") or env["CODEX_HOME"]) / "CLAUDE.md")))
        return SimpleNamespace(returncode=0, stdout="fixture" if argv[-1] == "--version" else "OK")

    def observation(account):
        seen.append(("reading", os.path.lexists(Path(account.home) / "CLAUDE.md")))
        return {"provider_id": "id-a", "pool_id": "pool-a", "auth_mode": "subscription"}

    config = {"host": "host-a", "registry": str(private / "registry.json"), "root": str(private / "homes"),
              "cells": {f"{provider}:primary": cell}}
    host = NativeHost(config, run=run, login=login, observation=observation)
    host.seen = seen
    return host


def enroll(host, provider="claude", pin=None):
    result = host.handle("enroll", provider=provider, alias="primary", expected_generation="unenrolled",
                         operation_id="one", generation="first", pin=pin)
    assert result["outcome"] == "ok", result
    return result, Path(result["binding"]["home"]) / "CLAUDE.md"


@pytest.mark.parametrize("pinned", [False, True])
def test_new_claude_login_links_the_shared_rules_after_its_last_reading(tmp_path, user_home, monkeypatch, pinned):
    monkeypatch.setattr("provider_cli_pin.validate", lambda pin: pin)
    monkeypatch.setattr("provider_cli_artifact.verify", lambda *_, **__: {"outcome": "ok"})
    monkeypatch.setattr("account_revalidation._valid_observation", lambda *_: True)
    source = shared_rules(user_home)
    host = native_host(tmp_path)
    result, rules = enroll(host, pin={"fixture": True} if pinned else None)
    assert rules.is_symlink() and os.readlink(rules) == str(source)
    assert [step for step, _ in host.seen] == ["reading", "turn", "reading"] + ["reading"] * (2 if pinned else 0)
    assert not any(linked for _, linked in host.seen) and "shared_rules" not in result
    # The link breaks no later check of the account folder.
    assert host.registry.active("claude", "primary", "host-a").generation == "first"


def test_new_login_without_shared_rules_or_for_codex_makes_no_link(tmp_path, user_home):
    _, rules = enroll(native_host(tmp_path))
    assert not os.path.lexists(rules)
    shared_rules(user_home)
    (tmp_path / "other").mkdir()
    _, rules = enroll(native_host(tmp_path / "other", "codex"), "codex")
    assert not os.path.lexists(rules)


def test_new_login_keeps_its_own_rules_file(tmp_path, user_home):
    shared_rules(user_home)
    _, rules = enroll(native_host(tmp_path, bootstrap={"CLAUDE.md": "Own rules"}))
    assert not rules.is_symlink() and rules.read_text() == "Own rules"


def test_link_fault_never_fails_the_login(tmp_path, user_home, monkeypatch, capfd):
    shared_rules(user_home)

    def refuse(*_):
        raise PermissionError("fixture")

    monkeypatch.setattr(os, "symlink", refuse)
    host = native_host(tmp_path)
    result, rules = enroll(host)
    assert result["shared_rules"] == "link_failed" and not os.path.lexists(rules)
    assert host._read_operation("one")["shared_rules"] == "link_failed"
    # The daemon reads this helper's stdout and stderr as one JSON answer.
    assert capfd.readouterr() == ("", "")


def test_rules_that_appear_during_the_login_are_no_fault(tmp_path, user_home, monkeypatch):
    shared_rules(user_home)

    def beaten(_, target):
        Path(target).write_text("Own rules")
        raise FileExistsError("fixture")

    monkeypatch.setattr(os, "symlink", beaten)
    result, rules = enroll(native_host(tmp_path))
    assert "shared_rules" not in result and rules.read_text() == "Own rules"


@pytest.mark.parametrize("state, expected", [
    ("linked", None), ("own file", None), ("nothing", "missing"), ("dead link", "broken"),
    ("nothing, no shared rules", None), ("dead link, no shared rules", "broken"),
])
def test_start_check_reports_a_folder_without_shared_rules(tmp_path, user_home, monkeypatch, state, expected):
    host = native_host(tmp_path)
    _, rules = enroll(host)
    if not state.endswith("no shared rules"):
        source = shared_rules(user_home)
    if state == "linked":
        rules.symlink_to(source)
    elif state == "own file":
        rules.write_text("Own rules")
    elif state.startswith("dead link"):
        rules.symlink_to(user_home / "gone.md")
    monkeypatch.setattr("provider_cli_pin.validate", lambda pin: pin)
    monkeypatch.setattr("provider_cli_artifact.verify", lambda *_, **__: {"outcome": "ok"})
    answer = host.handle("verify-artifact", provider="claude", alias="primary", expected_generation="first",
                         operation_id="two", pin={})
    assert answer == {"outcome": "ok", **({"shared_rules": expected} if expected else {})}


async def checked_daemon(server, runtime, answer):
    """The real admission against a fixture host whose answer carries `answer`."""
    await seed_pin(runtime)

    async def execute(account, action, operation_id, generation=None, *, pin=None):
        assert action == "verify-artifact"
        return {"outcome": "ok", "binding_key": account.key, "platform": "darwin-arm64",
                "artifact": pin["providers"][account.provider]["artifacts"]["darwin-arm64"],
                "pin_revision": pin["revision"], "pin_digest": digest(pin), "code_identity": code_identity(), **answer}

    runtime.executor = AccountExecutor(runtime, None, execute=execute)
    primary, _ = await bound_seat(server, runtime, "front-desk", "claude", "primary")
    await set_composite(server, primary)
    return primary


async def rules_notices(server):
    return await server.store.submit(lambda conn: [tuple(row) for row in conn.execute(
        "SELECT recipient_stream_id, body FROM v2_outbound_notices WHERE kind=?", (KIND,))])


async def seat_row(runtime, name, alias="primary"):
    account = await runtime.run(lambda a: a.select(host=HOST, provider="claude", alias=alias))
    return {"stream_id": f"{HOST}:{name}", "session_generation": name, "account_binding": account.public()}


async def stored_admission(server, row):
    key = f"provider_cli.admission:{row['stream_id']}:{row['session_generation']}"
    return json.loads(await server.store.submit(
        lambda conn: conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()[0]))


@pytest.mark.parametrize("state", ["missing", "broken"])
def test_start_without_shared_rules_warns_logs_and_files_one_notice_per_folder(daemon, tmp_path, caplog, state):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, _):
            answer = {"shared_rules": state}
            primary = await checked_daemon(daemon, runtime, answer)
            with caplog.at_level(logging.WARNING, "chat_streamd_v2.provider_accounts"):
                for name in ("one", "two"):
                    assert "shared rules" in await runtime.admit_launch(await seat_row(runtime, name))
            assert sum(f"action=shared_rules_{state}" in r.getMessage() for r in caplog.records) == 2
            filed = await rules_notices(daemon)
            assert [row[0] for row in filed] == [primary["stream_id"]]
            assert (await seat_row(runtime, "one"))["account_binding"]["home"] in filed[0][1]
            # Another folder is another notice.
            await runtime.admit_launch(await seat_row(runtime, "three", "restricted"))
            assert len(await rules_notices(daemon)) == 2
            # The stored proof has no trace of the check, so a replay after a repair is accepted.
            row = await seat_row(runtime, "one")
            assert "shared_rules" not in json.dumps(await stored_admission(daemon, row))
            answer.clear()
            assert await runtime.admit_launch(row) is None

    asyncio.run(run())


@pytest.mark.parametrize("answer", [{}, {"shared_rules": None}, {"shared_rules": ["unknown"]}])
def test_answer_without_a_finding_means_not_checked(daemon, tmp_path, answer):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, _):
            await checked_daemon(daemon, runtime, answer)
            row = await seat_row(runtime, "one")
            assert await runtime.admit_launch(row) is None
            assert await rules_notices(daemon) == []
            # The same start is still accepted when the folder is found missing later.
            answer["shared_rules"] = "missing"
            assert "shared rules" in await runtime.admit_launch(row)

    asyncio.run(run())


def test_notice_fault_and_absent_front_desk_never_stop_the_start(daemon, tmp_path, monkeypatch):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, _):
            await checked_daemon(daemon, runtime, {"shared_rules": "missing"})
            monkeypatch.setattr(runtime, "_primary_pair_conn", lambda conn: None)
            assert await runtime.admit_launch(await seat_row(runtime, "one"))
            assert await rules_notices(daemon) == []
            monkeypatch.undo()

            def broken(*_, **__):
                raise RuntimeError("fixture")

            monkeypatch.setattr(account_notices, "enqueue", broken)
            row = await seat_row(runtime, "two")
            assert await runtime.admit_launch(row)
            assert await stored_admission(daemon, row)
            monkeypatch.undo()
            # A start that could not tell the front desk leaves the notice to the next one.
            assert await runtime.admit_launch(await seat_row(runtime, "three"))
            assert len(await rules_notices(daemon)) == 1

    asyncio.run(run())


@pytest.mark.parametrize("state", ["missing", None])
def test_start_answer_carries_the_warning(daemon, tmp_path, state):  # noqa: F811
    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, native), operator(daemon) as socket:
            await checked_daemon(daemon, runtime, {"shared_rules": state} if state else {})
            reply = await socket.rpc({**spawn_request("claude", "primary"), "session_name": "fresh"})
            assert reply["type"] == "spawn.ok", reply
            assert native.created == 1
            found = [text for text in reply.get("warnings", []) if "shared rules" in text]
            assert len(found) == (1 if state else 0), reply

    asyncio.run(run())


def test_daemon_logs_a_link_the_login_could_not_make(daemon, tmp_path, caplog):  # noqa: F811
    from dataclasses import replace

    async def run():
        async with account_daemon(daemon, tmp_path) as (runtime, _):
            old = await runtime.run(lambda a: a.select(host=HOST, provider="claude", alias="primary"))
            fresh = replace(old, generation="fresh", home=str(tmp_path / "fresh"), default_revision=0)
            executor = AccountExecutor(runtime, None, execute=None)
            with caplog.at_level(logging.WARNING, "chat_streamd_v2.provider_accounts"):
                try:
                    await executor._finish_recovery(old, {"new_generation": "fresh"}, {
                        "state": "done", "outcome": "ok", "binding": fresh.public(), "shared_rules": "link_failed"}, "one")
                except Exception:  # noqa: BLE001 - the ledger commit needs a reserved generation
                    pass
            assert any("action=shared_rules_link_failed" in r.getMessage() for r in caplog.records)

    asyncio.run(run())
