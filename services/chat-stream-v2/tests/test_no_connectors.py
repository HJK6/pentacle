"""`spawn --no-connectors`: the start command, who inherits it, and what refuses it."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

import launch
from main import assemble_sessions
from provider_accounts import Binding
from sessions import VerbError
from spawnctl import SpawnCtl
from store import NO_CONNECTORS_DDL, Store
from test_spawn_resume import RESUME_ID, ResumeTmux, _install_successful_spawn, _write_transcript

HOST = "localhost"
CLAUDE = {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}
DENIED = ("AskUserQuestion,mcp__*,RemoteTrigger,DesignSync,WebFetch,WebSearch,"
          "Artifact,ArtifactData,ArtifactComments")


def _claude(tmp_path: Path, version: str = "2.1.321 (Claude Code)") -> Path:
    """A stand-in for Claude Code: answers --version, else records how it was started."""
    fake = tmp_path / "claude"
    fake.write_text(f"#!{sys.executable}\nimport json,os,sys\n"
                    f"if sys.argv[1:] == ['--version']: print({version!r}); raise SystemExit\n"
                    f"json.dump([sys.argv[1:], dict(os.environ)], open({str(tmp_path / 'seen.json')!r}, 'w'))\n")
    fake.chmod(0o700)
    return fake


def _machine(tmp_path: Path) -> launch.LocalMachine:
    cwd = tmp_path / "agent-workspace"
    cwd.mkdir(exist_ok=True)
    return launch.local_machine(HOST, cwd=str(cwd), claude_bin=str(_claude(tmp_path)), codex_bin="/bin/echo",
                                projects_root=str(tmp_path / "projects"), agent_orch_bin_dir="/bin")


# -- the start command --------------------------------------------------------

def _plan(tmp_path, *, managed, resume, **fields):
    machine, account = _machine(tmp_path), None
    if managed:
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        account = Binding("claude", "example", HOST, str(home), "login-a", "profile-a", machine.claude_bin, "2.1.321", "macos")
    root = tmp_path / ("home/projects" if managed else "projects")
    return launch.build_launch(
        machine, provider="claude", tmux_session="seat", launch_model="claude-opus-5-5", launch_effort="high",
        account_binding=account, resume_session_id=RESUME_ID if resume else None,
        resume_jsonl_path=str(root / "p" / f"{RESUME_ID}.jsonl") if resume else None, **fields)


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("managed", [False, True])
def test_command_carries_all_four_locks(tmp_path, managed, resume):
    plan = _plan(tmp_path, managed=managed, resume=resume, no_connectors=True)
    done = subprocess.run(["/bin/sh", "-c", plan.command], env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
                          capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    argv, env = json.loads((tmp_path / "seen.json").read_text())
    value = lambda flag: argv[argv.index(flag) + 1]  # noqa: E731
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert value("--disallowed-tools") == DENIED
    assert argv.count("--strict-mcp-config") == 1 and json.loads(value("--mcp-config")) == {"mcpServers": {}}
    assert argv.count("--settings") == 1  # a second one would replace the managed settings
    settings = json.loads(value("--settings"))
    assert settings.pop("disableClaudeAiConnectors") is True
    entries = settings.pop("hooks")["PreToolUse"]
    edit = entries.pop()
    assert edit["matcher"] == "Edit|Write|NotebookEdit"
    assert [e["matcher"] for e in entries] == (["Bash"] if managed else [])
    assert settings == ({"forceLoginMethod": "claudeai", "apiKeyHelper": "", "autoMemoryEnabled": False}
                        if managed else {})
    assert value("--resume" if resume else "--session-id") == plan.session_id


def test_command_without_the_option_is_unchanged(tmp_path):
    machine = _machine(tmp_path)
    plan = _plan(tmp_path, managed=False, resume=False)
    settings = shlex.split(plan.command)[shlex.split(plan.command).index("--settings") + 1]
    assert list(json.loads(settings)) == ["hooks"]
    assert plan.command == (
        f"cd {shlex.quote(machine.cwd)} && export PATH=/bin:$PATH && "
        f"PENTACLE_STREAM_ID={HOST}:seat AGENT_ORCH_STREAM_ID={HOST}:seat "
        f"AGENT_ORCH_STREAM_TOKEN_FILE={shlex.quote(plan.stream_token_file)} "
        f"exec {shlex.quote(machine.claude_bin)} --settings {shlex.quote(settings)} --dangerously-skip-permissions "
        "--permission-mode bypassPermissions --disallowed-tools AskUserQuestion "
        f"--model claude-opus-5-5 --effort high --session-id {plan.session_id}")
    managed = _plan(tmp_path, managed=True, resume=False).command
    assert "--setting-sources user --settings " in " ".join(shlex.split(shlex.split(managed)[-1]))
    assert not any(word in managed for word in ("CLAUDEAI", "disableClaudeAi", "mcp", "WebFetch", "Artifact"))


@pytest.mark.parametrize("provider", ["codex", "cursor", "gemini"])
def test_builder_refuses_another_provider(tmp_path, provider):
    with pytest.raises(ValueError, match="no_connectors_unsupported_provider"):
        launch.build_launch(_machine(tmp_path), provider=provider, tmux_session="seat", launch_model=None,
                            launch_effort=None, no_connectors=True)


# -- starts -------------------------------------------------------------------

class Env:
    def __init__(self, tmp_path):
        self.tmp_path, self.machine = tmp_path, _machine(tmp_path)
        self.path = tmp_path / "sessions.db"
        self.store = Store(str(self.path))
        self.store.start()
        self.tmux = ResumeTmux()
        self.sessions = assemble_sessions(self.store, tmux=self.tmux, local_host=HOST)
        self.ctl = SpawnCtl(self.store, self.sessions, tmux=self.tmux, machine=self.machine)
        self.commands = _install_successful_spawn(self.ctl, self.sessions, self.tmux)
        self.count = 0

    async def seat(self, name, **fields):
        self.tmux.alive.add(name)
        return await self.store.open_session(HOST, name, pane_status="pane_alive", provider="claude",
                                             effective_model="claude-opus-5-5", effective_effort="high", **fields)

    async def sql(self, statement, *args):
        def run(conn):
            rows = [dict(row) for row in conn.execute(statement, args).fetchall()]
            conn.commit()
            return rows
        return await self.store.submit(run)

    async def auth(self, name):
        row = await self.store.fetch_session(HOST, name)
        return {"token_verified": True, "stream_id": f"{HOST}:{name}", "session_generation": row["session_generation"]}

    async def spawn(self, **msg):
        self.count += 1
        return await self.ctl.spawn({"objective": "Fixture work", "request_id": f"r{self.count}", **msg}, HOST)

    async def refused(self, code, **msg):
        before = len(self.commands)
        with pytest.raises(VerbError) as caught:
            await self.spawn(**msg)
        assert caught.value.code == code, (caught.value.code, str(caught.value))
        assert len(self.commands) == before
        # Refused before the claim: nothing is left that a later start would meet.
        assert await self.sql("SELECT * FROM v2_stream_reservations") == []
        assert await self.sql("SELECT * FROM v2_handoff_successors") == []


def scenario(tmp_path, fn):
    async def run():
        env = Env(tmp_path)
        import thread_registry
        await env.store.submit(thread_registry.initialize)
        try:
            await fn(env)
        finally:
            env.store.stop()
    asyncio.run(run())


def _locked(command):
    found = [lock in command for lock in ("ENABLE_CLAUDEAI_MCP_SERVERS=false", "disableClaudeAiConnectors",
                                          "--strict-mcp-config", "mcp__*")]
    assert len(set(found)) == 1, command
    return found[0]


async def _origin(env, how, off):
    """Set up one way to start a seat from a source that has the option or not."""
    if how == "request":
        return {**CLAUDE, **({"no_connectors": True} if off else {})}
    if how == "same_name":
        await env.seat("source", no_connectors=off)
        await env.store.mark_closed(HOST, "source", closed_at="2026-12-24T00:00:00Z", pane_status="pane_dead")
        env.tmux.alive.discard("source")
        return {**CLAUDE, "session_name": "source"}
    if how in ("resume", "resume_earlier_id", "resume_archived"):
        _write_transcript(env.machine)
        await env.seat("source", no_connectors=off, claude_session_id=RESUME_ID)
        if how != "resume":
            await env.store.update_session(HOST, "source", claude_session_id="0c1de42c-7d2f-49f8-9a3f-1d3b7b1f2a10")
        await env.store.mark_closed(HOST, "source", closed_at="2026-12-24T00:00:00Z", pane_status="pane_dead")
        env.tmux.alive.discard("source")
        if how == "resume_archived":
            await env.sql("DELETE FROM sessions WHERE session_name='source'")
        return {**CLAUDE, "resume_session_id": RESUME_ID}
    await env.seat("source", no_connectors=off, role="worker")
    if how == "handoff":
        return {"handoff": True, "handoff_from_stream_id": f"{HOST}:source", "_auth_context": await env.auth("source")}
    if how == "child":
        return {**CLAUDE, "parent_stream_id": f"{HOST}:source"}
    if how == "caller_top_level":
        return {**CLAUDE, "top_level": True, "visibility": "default",
                "_auth_context": {**await env.auth("source"), "ruled_release": True}}
    assert how == "scheduler"
    return {**CLAUDE, "_auth_context": {"service_authenticated": True, "service_actor": "daemon:scheduler",
                                        "token_verified": True, "stream_id": f"{HOST}:source"}}


@pytest.mark.parametrize("off", [True, False])
@pytest.mark.parametrize("how", ["request", "same_name", "resume", "resume_earlier_id", "resume_archived",
                                 "handoff", "child", "caller_top_level", "scheduler"])
def test_every_start_keeps_the_option_and_only_the_option(tmp_path, how, off):
    async def check(env):
        reply = await env.spawn(**await _origin(env, how, off))
        assert reply["type"] == "spawn.ok"
        assert _locked(env.commands[-1]) is off
        row = await env.store.fetch_session(*reply["stream_id"].split(":", 1))
        assert row["no_connectors"] is off
        # The next generation too: the stored value, not the request, decides.
        child = await env.spawn(**CLAUDE, parent_stream_id=reply["stream_id"])
        assert _locked(env.commands[-1]) is off
        assert (await env.store.fetch_session(*child["stream_id"].split(":", 1)))["no_connectors"] is off
    scenario(tmp_path, check)


@pytest.mark.parametrize("how", ["child", "handoff"])
def test_request_cannot_switch_the_option_off(tmp_path, how):
    async def check(env):
        reply = await env.spawn(**await _origin(env, how, True), no_connectors=False)
        assert _locked(env.commands[-1])
        assert (await env.store.fetch_session(*reply["stream_id"].split(":", 1)))["no_connectors"] is True
    scenario(tmp_path, check)


# -- refusals, each before the claim ------------------------------------------

async def _handoff_still_works(env):
    reply = await env.spawn(handoff=True, handoff_from_stream_id=f"{HOST}:source", _auth_context=await env.auth("source"))
    assert reply["type"] == "spawn.ok"
    assert len(await env.sql("SELECT * FROM v2_handoff_successors")) == 1


@pytest.mark.parametrize("case", ["codex_handoff", "codex_child", "raw_command", "not_boolean", "stored_value",
                                  "old_claude", "unknown_claude", "no_claude"])
def test_refusal_leaves_no_claim_and_the_seat_can_hand_off(tmp_path, case):
    async def check(env):
        await env.seat("source", no_connectors=True, role="worker")
        handoff = {"handoff": True, "handoff_from_stream_id": f"{HOST}:source", "_auth_context": await env.auth("source")}
        if case == "codex_handoff":
            await env.refused("no_connectors_unsupported_provider", **handoff, provider="codex", model="gpt-6.2-sol", effort="high")
        elif case == "codex_child":
            await env.refused("no_connectors_unsupported_provider", provider="codex", model="gpt-6.2-sol", effort="high",
                              parent_stream_id=f"{HOST}:source")
        elif case == "raw_command":
            await env.refused("no_connectors_requires_native_launch", **handoff, command="claude")
        elif case == "not_boolean":
            await env.refused("no_connectors_unreadable", **handoff, no_connectors="yes")
        elif case == "stored_value":
            await env.sql("UPDATE sessions SET no_connectors=7 WHERE session_name='source'")
            await env.refused("no_connectors_unreadable", **handoff)
            await env.sql("UPDATE sessions SET no_connectors=1 WHERE session_name='source'")
        else:
            if case == "no_claude":
                (env.tmp_path / "claude").unlink()
            else:
                _claude(env.tmp_path, "2.1.320 (Claude Code)" if case == "old_claude" else "nightly")
            await env.refused("no_connectors_claude_too_old", **handoff)
            _claude(env.tmp_path, "2.2.0 (Claude Code)")
        await _handoff_still_works(env)
        assert _locked(env.commands[-1])
    scenario(tmp_path, check)


@pytest.mark.parametrize("off", [True, False])
@pytest.mark.parametrize("how", ["request", "child", "caller_top_level", "handoff", "resume"])
def test_cursor_start_is_refused_and_never_started_without_the_option(tmp_path, monkeypatch, how, off):
    import cursor_admission
    asked = []

    def signed_out(*_args, **_kwargs):
        asked.append(1)
        raise ValueError("cursor_not_authenticated")
    monkeypatch.setattr(cursor_admission, "prepare_cursor", signed_out)

    async def check(env):
        if how == "resume":
            chat = {"session_id": RESUME_ID, "chat_id": RESUME_ID, "cwd": str(tmp_path), "model": "auto"}
            await env.store.open_session(HOST, "chat", pane_status="pane_alive", provider="cursor",
                                         claude_session_id=RESUME_ID, observer_binding={"cursor": chat})
            await env.store.mark_closed(HOST, "chat", closed_at="2026-12-24T00:00:00Z", pane_status="pane_dead")
            msg = {"resume_session_id": RESUME_ID, **({"no_connectors": True} if off else {})}
        else:
            msg = await _origin(env, how, off)
        # The one difference between the two: with the option Cursor itself is never asked.
        await env.refused("no_connectors_unsupported_provider" if off else "cursor_not_authenticated",
                          **{**msg, "provider": "cursor", "model": "auto", "effort": "default"})
        assert bool(asked) is not off
    scenario(tmp_path, check)


def test_start_that_names_no_provider_is_refused(tmp_path):
    async def check(env):
        env.ctl.default_command = "echo started"
        await env.refused("no_connectors_unsupported_provider", no_connectors=True)
        # The last step before the command refuses by itself, whoever asks it.
        with pytest.raises(VerbError) as caught:
            await env.ctl._resolve_launch({"_connectors_off": True}, HOST, "seat")
        assert caught.value.code == "no_connectors_unsupported_provider"
        assert "echo started" in (await env.ctl._resolve_launch({}, HOST, "seat"))[0]
    scenario(tmp_path, check)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_routed_start_is_locked_or_refused(tmp_path, provider):
    from tests.test_model_routing_integration import OP, draft, publish

    async def check(env):
        await publish(env.ctl, {**draft(), "preferred_provider": provider})
        routed = {"routing": {"version": 1, "complexity": "medium"}, "role": "worker", "ready_marker": "READY",
                  "_auth_context": dict(OP), "no_connectors": True}
        if provider == "codex":
            await env.refused("no_connectors_unsupported_provider", **routed)
            return
        reply = await env.spawn(**routed)
        assert _locked(env.commands[-1])
        assert (await env.store.fetch_session(*reply["stream_id"].split(":", 1)))["no_connectors"] is True
    scenario(tmp_path, check)


def test_unreadable_session_history_refuses_a_resume(tmp_path, monkeypatch):
    async def check(env):
        msg = await _origin(env, "resume_archived", False)

        async def broken(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(env.store, "read_feature", broken)
        await env.refused("no_connectors_unreadable", **msg)
        monkeypatch.undo()
        assert (await env.spawn(**msg))["type"] == "spawn.ok"
    scenario(tmp_path, check)


def test_protected_seats_are_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")

    async def check(env):
        for fields in ({"role": "assistant"}, {"role": "advisor"}, {"_advisor_session": True}):
            await env.refused("no_connectors_protected_seat", **CLAUDE, no_connectors=True, **fields, _auth_context={
                "operator_authenticated": True, "operator_principal": "operator:11111111-1111-4111-8111-111111111111"})
        monkeypatch.setattr(env.sessions.assistant, "is_front_desk_seat", lambda stream, fields: True)
        await env.refused("no_connectors_protected_seat", **CLAUDE, no_connectors=True)
        assert (await env.spawn(**CLAUDE))["type"] == "spawn.ok"
    scenario(tmp_path, check)


def test_managed_account_version_is_checked_without_starting_claude(tmp_path, monkeypatch):
    async def check(env):
        async def never(*_args, **_kwargs):
            raise AssertionError("no process")
        import tmux_transport
        monkeypatch.setattr(tmux_transport, "_exec", never)
        for version, fine in (("2.1.321", True), ("2.1.400 (Claude Code)", True), ("2.1.99", False), ("", False)):
            check = env.ctl._require_connector_locks(HOST, SimpleNamespace(version=version))
            if fine:
                await check
                continue
            with pytest.raises(VerbError) as caught:
                await check
            assert caught.value.code == "no_connectors_claude_too_old"
    scenario(tmp_path, check)


def test_target_machine_answers_for_its_own_claude(tmp_path):
    async def check(env):
        asked = []

        class Hosts:
            async def run_command(self, host, *args, timeout):
                asked.append((host, args))
                return answer

        env.ctl.hosts = Hosts()
        env.ctl._launch_machine = lambda host, provider: env.machine
        for answer, fine in (((0, "2.1.321 (Claude Code)\n"), True), ((0, "2.1.320 (Claude Code)\n"), False),
                             ((255, "2.1.321 (Claude Code)\n"), False), ((0, "banner\n2.1.321"), False)):
            if fine:
                await env.ctl._require_connector_locks("peer", None)
                continue
            with pytest.raises(VerbError) as caught:
                await env.ctl._require_connector_locks("peer", None)
            assert caught.value.code == "no_connectors_claude_too_old"
        assert set(asked) == {("peer", (env.machine.claude_bin, "--version"))}
    scenario(tmp_path, check)


def test_hello_answers_only_a_client_that_asks(tmp_path):
    from main import assemble_server

    async def check(env):
        server = assemble_server(store=env.store, sessions=env.sessions, local_host=HOST)
        server.spawnctl = env.ctl
        hello = {"type": "hello", "subscribe": {"mode": "rpc", "snapshot": False}}
        plain = (await server._on_hello_inner(dict(hello)))[0]
        asked = (await server._on_hello_inner({**hello, "capabilities": {"seat_no_connectors_v1": True}}))[0]
        assert plain["type"] == asked["type"] == "ready"
        assert "seat_no_connectors_v1" not in plain.get("capabilities", {})
        assert asked["capabilities"]["seat_no_connectors_v1"] is True
    scenario(tmp_path, check)


@pytest.mark.parametrize("value", [7, -1, "", b""])
@pytest.mark.parametrize("how", ["same_name", "handoff", "child", "resume"])
def test_stored_value_counts_only_as_zero_or_one(tmp_path, how, value):
    async def check(env):
        msg = await _origin(env, how, False)
        await env.sql("UPDATE sessions SET no_connectors=? WHERE session_name='source'", value)
        await env.sessions.refresh()
        await env.refused("no_connectors_unreadable", **msg)
    scenario(tmp_path, check)


@pytest.mark.parametrize("off", [True, False])
@pytest.mark.parametrize("how", ["resume", "resume_earlier_id", "resume_archived", "handoff"])
def test_another_spelling_of_an_id_is_the_same_id(tmp_path, how, off):
    async def check(env):
        msg = await _origin(env, how, off)
        if how == "handoff":
            msg.update(handoff_from_stream_id=f" {HOST}:source ", _auth_context={
                "operator_authenticated": True, "operator_principal": "operator:11111111-1111-4111-8111-111111111111"})
        else:
            msg["resume_session_id"] = f" {RESUME_ID.upper()}\t"
        reply = await env.spawn(**msg)
        assert _locked(env.commands[-1]) is off
        row = await env.store.fetch_session(*reply["stream_id"].split(":", 1))
        assert row["no_connectors"] is off
        if how == "handoff":
            assert row["handoff_from_stream_id"] == f"{HOST}:source"
        else:
            assert row["claude_session_id"] == RESUME_ID and f"--resume {RESUME_ID}" in env.commands[-1]
            known = await env.sql("SELECT claude_session_id FROM v2_no_connectors_transcripts WHERE claude_session_id=?", RESUME_ID)
            assert bool(known) is off
    scenario(tmp_path, check)


@pytest.mark.parametrize("off", [True, False])
def test_resume_repeated_in_another_spelling_is_the_same_request(tmp_path, off):
    async def check(env):
        msg = {**await _origin(env, "resume", off), "request_id": "one", "idempotency_key": "one"}
        hashes, claim = [], env.store.atomic_claim_or_replay

        async def noted(*args, **kwargs):
            hashes.append(kwargs["request_payload_hash"])
            return await claim(*args, **kwargs)
        env.store.atomic_claim_or_replay = noted
        await env.spawn(**{**msg, "resume_session_id": f" {RESUME_ID.upper()}"})
        await env.store.set_spawn_outcome(HOST, "source", "delivered", request_id="one", idempotency_key="one",
                                          request_payload_hash=hashes[0], delivery_receipt={"state": "not_requested"})
        env.tmux.alive.discard("source")
        # The seat has ended, so the answer to a repeat is "that seat is dead", not "another request".
        for change, code in (({}, "replayed_stream_dead"), ({"objective": "Other work"}, "idempotency_key_conflict")):
            with pytest.raises(VerbError) as caught:
                await env.spawn(**{**msg, **change})
            assert caught.value.code == code, (caught.value.code, str(caught.value))
        assert len(env.commands) == 1 and _locked(env.commands[0]) is off
    scenario(tmp_path, check)


def test_ordinary_row_with_a_session_of_such_a_seat_is_locked_too(tmp_path):
    async def check(env):
        await _origin(env, "resume_archived", True)
        # An ordinary seat took up that session itself; the kept id still counts.
        await env.seat("other", claude_session_id=RESUME_ID)
        await env.store.mark_closed(HOST, "other", closed_at="2026-12-24T00:00:00Z", pane_status="pane_dead")
        env.tmux.alive.discard("other")
        assert (await env.spawn(**CLAUDE, resume_session_id=RESUME_ID))["stream_id"] == f"{HOST}:other"
        assert _locked(env.commands[-1])
    scenario(tmp_path, check)


def test_name_used_by_such_a_seat_after_the_decision_is_refused_before_the_claim(tmp_path):
    async def check(env):
        await env.seat("source", role="worker")
        resolve = env.ctl._resolve_launch

        async def meanwhile(*args):
            await env.seat("next", no_connectors=True)
            await env.store.mark_closed(HOST, "next", closed_at="2026-12-24T00:00:00Z", pane_status="pane_dead")
            env.tmux.alive.discard("next")
            return await resolve(*args)

        env.ctl._resolve_launch = meanwhile
        handoff = {"handoff": True, "handoff_from_stream_id": f"{HOST}:source", "_auth_context": await env.auth("source"),
                   "session_name": "next"}
        await env.refused("stream_id_unavailable", **handoff)
        env.ctl._resolve_launch = resolve
        # The next try decides again, now from the row that is there.
        assert (await env.spawn(**handoff))["type"] == "spawn.ok"
        assert _locked(env.commands[-1])
    scenario(tmp_path, check)


@pytest.mark.parametrize("how", ["request", "child", "handoff", "resume", "caller_top_level"])
def test_an_ordinary_start_reads_nothing_more(tmp_path, monkeypatch, how):
    async def check(env):
        msg = await _origin(env, how, False)
        await env.sessions.refresh()
        decide, deciding, reads = env.ctl._connectors_off, [], []

        async def watched(*args, **kwargs):
            deciding.append(True)
            try:
                return await decide(*args, **kwargs)
            finally:
                deciding.clear()

        for name in ("submit", "read_feature"):
            real = getattr(env.store, name)
            monkeypatch.setattr(env.store, name, lambda fn, *a, _real=real, **k: (
                reads.append(fn) if deciding else None, _real(fn, *a, **k))[1])
        monkeypatch.setattr(env.ctl, "_connectors_off", watched)
        statements = []
        await env.store.submit(lambda conn: conn.set_trace_callback(statements.append))
        assert (await env.spawn(**msg))["type"] == "spawn.ok"
        await env.store.submit(lambda conn: conn.set_trace_callback(None))
        assert reads == []
        # Only a resume asks at all, inside the one read of its retained row.
        assert len([text for text in statements if "no_connectors" in text]) == (1 if how == "resume" else 0)
    scenario(tmp_path, check)


def test_opening_the_database_again_changes_nothing(tmp_path):
    async def check(env):
        schema = lambda: env.sql("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")  # noqa: E731
        await env.seat("source", no_connectors=True, claude_session_id=RESUME_ID)
        before = await schema()
        assert {row["name"] for row in before if "no_connectors" in row["name"] and row["type"] != "index"} == {
            f"v2_no_connectors_{name}" for name in ("transcripts", "transcript_ai", "transcript_au")}
        env.store.stop()
        env.store.start()
        assert await schema() == before
        assert (await env.store.fetch_session(HOST, "source"))["no_connectors"] is True
        assert await env.sql("SELECT * FROM v2_no_connectors_transcripts") == [{"claude_session_id": RESUME_ID}]
    scenario(tmp_path, check)
    assert len(NO_CONNECTORS_DDL) == 3


# -- schedules, recurring rules, authority and host transfer --------------------

@pytest.mark.parametrize("why", ["request", "seat"])
@pytest.mark.parametrize("verb", ["insert", "create", "update"])
def test_schedule_is_refused_in_words_and_nothing_is_stored(tmp_path, verb, why):
    from test_recurring_schedule import create_rule
    from test_window_schedule_contract import harness, message, run, schedule_insert

    store, _sessions, _comms, spawn, surface = harness(tmp_path)
    try:
        rule = create_rule(surface) if verb == "update" else None
        run(store.submit(lambda conn: (conn.execute(
            "INSERT OR IGNORE INTO sessions(host,session_name,created_at,status) VALUES(?,'requester','c','open')", (_sessions.local_host,)),
            conn.commit())))
        stored = lambda: run(store.submit(lambda conn: [  # noqa: E731
            [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
            for table in ("v2_schedules", "v2_recurring_schedules", "v2_operation_receipts")]))
        before, admissions = stored(), len(spawn.admissions)
        asked = {"no_connectors": True} if why == "request" else {}
        if why == "seat":
            session = surface._session

            async def without_tools(stream_id):
                return {**(await session(stream_id)), "no_connectors": True}
            surface._session = without_tools
        with pytest.raises(VerbError) as caught:
            if verb == "insert":
                schedule_insert(surface, **asked)
            elif verb == "create":
                create_rule(surface, **asked)
            else:
                run(surface.recurring_update(message("schedule.recurring.update", f"{_sessions.local_host}:requester",
                                                     recurring_id=rule["recurring_id"], initial_prompt="Other work.", **asked)))
        assert caught.value.code == "no_connectors_schedule_unsupported"
        words = "cannot be started by a schedule" if why == "request" else "cannot create or change a schedule"
        assert words in str(caught.value) and "without account tools" in str(caught.value)
        assert "nothing was stored" in str(caught.value)
        assert stored() == before and len(spawn.admissions) == admissions
    finally:
        store.stop()


@pytest.mark.parametrize("off", [True, False])
@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_schedule_from_elsewhere_never_brings_the_tools_back(tmp_path, provider, off):
    from test_window_schedule_contract import FakeComms, FakeSessions, FakeSpawn, future_time, message
    from test_window_schedule_contract import SPEC
    from window_schedule import WindowSchedule

    async def check(env):
        await env.seat("source", no_connectors=off, role="worker")
        surface = WindowSchedule(env.store, FakeSessions(), FakeComms("delivered"), FakeSpawn(), local_host=HOST)
        surface.mark_store_ready()
        session = surface._session

        async def session_of(stream_id):
            return await (env.store.fetch_session(HOST, "source") if stream_id == f"{HOST}:source" else session(stream_id))
        surface._session = session_of
        model = "claude-opus-5-5" if provider == "claude" else "gpt-6.2-sol"
        schedule = (await surface.schedule_insert(message(
            "schedule.insert", f"{surface.sessions.local_host}:requester", objective="Fixture", fires_at_utc=future_time(), target_host=HOST,
            provider=provider, model=model, effort="high", spec_ids=[SPEC], parent_stream_id=f"{HOST}:source")))["schedule"]
        surface.spawnctl, resolve = env.ctl, env.ctl._resolve_spec_binding
        # No spec tree here: the start binds nothing, all else is the real path.
        env.ctl._resolve_spec_binding = lambda msg, *rest: resolve(
            {key: value for key, value in msg.items() if key not in ("spec_id", "spec_ids")}, *rest)
        if off and provider == "codex":
            with pytest.raises(VerbError):
                await surface._fire_schedule(schedule["schedule_id"])
            assert env.commands == []
            (row,) = await env.sql("SELECT * FROM v2_schedules")
            assert "no_connectors_unsupported_provider" in json.dumps(row)
            return
        await surface._fire_schedule(schedule["schedule_id"])
        assert [_locked(command) for command in env.commands] == [off]
    scenario(tmp_path, check)


@pytest.mark.parametrize("off", [True, False])
def test_seat_without_connectors_is_not_bound_as_front_desk(off):
    from test_assistant_hot_rebind import A, B, _seat, record_handoff_proof

    async def run():
        store = Store(":memory:")
        store.start()
        try:
            old = await _seat(store, A)
            new = await _seat(store, B, no_connectors=off, handoff_from_stream_id=A)
            await record_handoff_proof(store, B, A)
            bound = lambda: store.submit(lambda conn: conn.execute(  # noqa: E731
                "SELECT stream_id FROM v2_assistant_direct_binding").fetchall())
            rebind = lambda: store.rebind_assistant(  # noqa: E731
                env_binding={"stream_id": A, "generation": old["session_generation"]}, actor_stream_id=B,
                actor_generation=new["session_generation"], target_stream_id=B,
                target_generation=new["session_generation"], request_id="bind", expected_revision=0)
            recover = lambda: store.recover_assistant_binding(name="other", target_stream_id=B)  # noqa: E731
            for bind in (rebind, recover):
                if off:
                    with pytest.raises(ValueError, match="assistant_rebind_target_no_connectors"):
                        await bind()
                    assert await bound() == []
                else:
                    await bind()
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("off", [True, False])
def test_seat_without_connectors_is_not_bound_as_ruling_authority(tmp_path, off):
    from test_assistant_lane_rulings import _rulings_rig

    async def run():
        store = Store(":memory:")
        store.start()
        try:
            primary, _advisor, server, _ = await _rulings_rig(store)
            await store.update_session("fixture-advisor", "astra", no_connectors=off)
            brief = tmp_path / "brief"
            brief.write_text("Fixture brief")
            keys = lambda: store.submit(lambda conn: sorted(tuple(row) for row in conn.execute(  # noqa: E731
                "SELECT k,v FROM kv WHERE k GLOB 'assistant.authority.*'")))
            before = await keys()
            bind = server.lane_rulings.configure(
                "fixture-advisor:astra", actor_stream_id="fixture-root:primary",
                actor_generation=primary["session_generation"], brief_file=str(brief))
            if off:
                with pytest.raises(ValueError, match="assistant_authority_target_no_connectors"):
                    await bind
                assert await keys() == before
            else:
                await bind
                assert await keys() != before
            # A selection from the environment is not usable either.
            assert (await server.lane_rulings.binding())["state"] == ("unavailable" if off else "ready")
        finally:
            store.stop()
    asyncio.run(run())


def test_host_transfer_refuses_the_seat_before_anything_is_written(tmp_path):
    from store_host_transfer import TransferError
    from test_assistant_recovery_command import ADVISOR, fixture
    from test_host_transfer_authority import claim_bundle

    async def run():
        async with fixture(tmp_path) as (store, server, composite, gateway, *_):
            await store.update_session(*ADVISOR.split(":", 1), no_connectors=True)
            with pytest.raises(TransferError, match="transfer_seat_no_connectors"):
                await claim_bundle(store, server, gateway, composite)
            for table in ("v2_host_transfers", "v2_host_transfer_seats"):
                assert await store.submit(lambda conn: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]) == 0
    asyncio.run(run())
