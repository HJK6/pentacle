"""Native Claude resume contract, lifecycle guards, and recovery evidence."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import agent_refusals
import launch
import pytest
import spawnctl as spawnctl_mod
from satellite import Satellite, SatelliteConfig, _DiscoveredPane
from sessions import Sessions, VerbError
from main import assemble_sessions
from spawnctl import SpawnCtl
from store import Store


RESUME_ID = "531c40b0-706d-47d7-b2f9-24e61b50b216"
LOCAL = launch.local_machine(
    "fixture-host",
    cwd="/tmp/public-test",
    claude_bin="/opt/example/bin/claude",
    codex_bin="/opt/example/bin/codex",
    projects_root="/tmp/projects",
)


class ResumeTmux:
    def __init__(self) -> None:
        self.alive: set[str] = set()
        self.commands: list[str] = []
        self.staged: list[tuple[str, bytes]] = []

    async def has_session(self, name: str) -> bool:
        return name in self.alive

    async def session_state(self, name: str) -> str:
        return "alive" if name in self.alive else "gone"

    async def stage_text(self, path: str, _data: bytes) -> None:
        self.staged.append((path, _data))


def _machine(tmp_path: Path) -> launch.LocalMachine:
    cwd = tmp_path / "agent-workspace"
    cwd.mkdir()
    return launch.local_machine(
        "localhost",
        cwd=str(cwd),
        claude_bin="/bin/echo",
        codex_bin="/bin/echo",
        projects_root=str(tmp_path / ".claude" / "projects"),
        agent_orch_bin_dir="/bin",
    )


def _write_transcript(
    machine: launch.LocalMachine,
    *,
    session_id: str = RESUME_ID,
    embedded_id: str | None = None,
    transcript_cwd: str | None = None,
) -> Path:
    bound_cwd = transcript_cwd or machine.cwd
    path = Path(launch.jsonl_path_for(machine, bound_cwd, session_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "mode", "mode": "normal", "sessionId": embedded_id or session_id},
        {
            "type": "user", "sessionId": embedded_id or session_id, "uuid": "u1",
            "cwd": bound_cwd,
            "message": {"role": "user", "content": "Discuss the Fable Altum client flow."},
        },
        {
            "type": "assistant", "sessionId": embedded_id or session_id, "uuid": "a1",
            "cwd": bound_cwd,
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "The original context is available."}],
            },
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


async def _closed_prior(store: Store, path: Path, *, host: str = "localhost") -> dict:
    row = await store.open_session(
        host,
        "v2-original-fable",
        provider="claude",
        claude_session_id=RESUME_ID,
        jsonl_path=str(path),
        role="lead",
        visibility="default",
        title="Fable Altum",
        objective="Preserve the original client-flow discussion",
        objective_source="explicit",
        no_watch=True,
    )
    assert row is not None
    closed = await store.mark_closed(
        host,
        "v2-original-fable",
        closed_at="2026-09-15T00:00:00Z",
        pane_status="pane_dead",
        expected_generation=str(row["session_generation"]),
        close_kind="operator_close",
    )
    assert closed is not None
    return closed


def _install_successful_spawn(ctl: SpawnCtl, sessions: Sessions, tmux: ResumeTmux) -> list[str]:
    commands: list[str] = []

    async def _spawn_fenced(
        host, name, request_id, command, _brief, _ready_marker, _msg, created,
        _creation_uncertain, open_fields, _resolution, _tmux, delivery_receipt,
        _nonce="", *, admission=None, attempt=0, total_attempts=1,
    ):
        del attempt, total_attempts
        commands.append(command)
        created[0] = True
        tmux.alive.add(name)
        session = await sessions.open(
            host, name, **open_fields, pane_pid="4321",
            pane_status="pane_alive", fence=request_id,
        )
        reply = {
            "type": "spawn.ok", "ok": True, "stream_id": f"{host}:{name}",
            "state": "ready", "session": session,
            "initial_prompt_delivery": delivery_receipt,
        }
        if admission is not None and not admission.done():
            admission.set_result(reply)
        return reply

    ctl._spawn_fenced = _spawn_fenced  # type: ignore[method-assign]
    return commands


def test_resume_payload_builds_native_resume_launch_without_fresh_session_id() -> None:
    """The accepted RPC field must control the native provider launch identity."""
    controller = SpawnCtl(
        store=None,
        sessions=SimpleNamespace(local_host=LOCAL.name),
        tmux=object(),
        machine=LOCAL,
        hosts=None,
    )

    command, _resolution, overrides = asyncio.run(
        controller._resolve_launch(
            {
                "provider": "claude",
                "model": "claude-fable-5-1",
                "effort": "high",
                "resume_session_id": RESUME_ID,
            },
            "fixture-host",
            "v2-resumed",
        )
    )

    assert f"--resume {RESUME_ID}" in command
    assert "--session-id" not in command
    assert overrides["claude_session_id"] == RESUME_ID
    assert overrides["jsonl_path"].endswith(f"/{RESUME_ID}.jsonl")


def test_fresh_claude_spawn_still_mints_session_id() -> None:
    plan = launch.build_launch(
        LOCAL,
        provider="claude",
        tmux_session="v2-fresh",
        launch_model=None,
        launch_effort=None,
    )
    assert "--session-id" in plan.command
    assert "--resume" not in plan.command
    assert plan.session_id != RESUME_ID


def test_resume_discovers_original_project_cwd_when_machine_default_moved(tmp_path: Path) -> None:
    async def _go() -> tuple[str, str, str]:
        machine = _machine(tmp_path)
        original_cwd = tmp_path / "original-agent-workspace"
        original_cwd.mkdir()
        path = _write_transcript(machine, transcript_cwd=str(original_cwd))
        store = Store(":memory:")
        store.start()
        try:
            tmux = ResumeTmux()
            ctl = SpawnCtl(
                store, assemble_sessions(store, tmux=tmux, local_host="localhost"),
                tmux=tmux, machine=machine,
            )
            _name, found_path, found_cwd, _prior = await ctl._resolve_resume_target(
                {"provider": "claude", "resume_session_id": RESUME_ID},
                "localhost", tmux,
            )
            command, _resolution, _overrides = await ctl._resolve_launch(
                {
                    "provider": "claude", "resume_session_id": RESUME_ID,
                    "_resume_jsonl_path": found_path, "_resume_cwd": found_cwd,
                },
                "localhost", "v2-resume-test",
            )
            return found_path, found_cwd, command
        finally:
            store.stop()

    found_path, found_cwd, command = asyncio.run(_go())
    assert found_path.endswith(f"/{RESUME_ID}.jsonl")
    assert found_cwd == str((tmp_path / "original-agent-workspace").resolve())
    assert command.startswith(f"cd {found_cwd} && ")


def test_remote_resume_probe_binds_unique_transcript_and_original_cwd(tmp_path: Path) -> None:
    machine = _machine(tmp_path)
    original_cwd = tmp_path / "remote-original-workspace"
    original_cwd.mkdir()
    path = _write_transcript(machine, transcript_cwd=str(original_cwd))
    result = subprocess.run(
        [
            sys.executable, "-c", spawnctl_mod._REMOTE_RESUME_PROBE,
            machine.projects_root, RESUME_ID,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    evidence = json.loads(result.stdout)
    assert evidence == {
        "state": "ok",
        "path": str(path.resolve()),
        "cwd": str(original_cwd.resolve()),
    }


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ({"provider": "gemini", "resume_session_id": RESUME_ID}, "resume_unsupported_provider"),
        ({"provider": "claude", "resume_session_id": RESUME_ID, "parent_stream_id": "h:p"}, "resume_conflicts_with_lineage"),
        ({"provider": "claude", "resume_session_id": RESUME_ID, "handoff": True}, "resume_conflicts_with_lineage"),
        ({"provider": "claude", "resume_session_id": RESUME_ID, "session_name": "chosen"}, "resume_conflicts_with_identity"),
        ({"provider": "claude", "resume_session_id": RESUME_ID, "command": "claude --resume"}, "resume_requires_native_launch"),
        # New rows go last: the case ids carry the row index and the gate compares them with main.
        ({"provider": "cursor", "resume_session_id": RESUME_ID}, "cursor_resume_not_found"),
    ],
)
def test_resume_rejects_provider_lineage_and_launcher_overrides(
    tmp_path: Path, message: dict, code: str,
) -> None:
    async def _go() -> str:
        store = Store(":memory:")
        store.start()
        try:
            machine = _machine(tmp_path)
            _write_transcript(machine)
            tmux = ResumeTmux()
            ctl = SpawnCtl(store, assemble_sessions(store, tmux=tmux, local_host="localhost"), tmux=tmux, machine=machine)
            with pytest.raises(VerbError) as raised:
                await ctl._resolve_resume_target(message, "localhost", tmux)
            return raised.value.code
        finally:
            store.stop()

    assert asyncio.run(_go()) == code


def test_resume_rejects_missing_foreign_cross_host_and_live_targets(tmp_path: Path) -> None:
    async def _go() -> list[str]:
        codes: list[str] = []
        machine = _machine(tmp_path)
        tmux = ResumeTmux()
        store = Store(":memory:")
        store.start()
        try:
            ctl = SpawnCtl(store, assemble_sessions(store, tmux=tmux, local_host="localhost"), tmux=tmux, machine=machine)
            msg = {"provider": "claude", "resume_session_id": RESUME_ID}
            with pytest.raises(VerbError) as raised:
                await ctl._resolve_resume_target(msg, "localhost", tmux)
            codes.append(raised.value.code)

            _write_transcript(
                machine,
                embedded_id="11111111-1111-4111-8111-111111111111",
            )
            with pytest.raises(VerbError) as raised:
                await ctl._resolve_resume_target(msg, "localhost", tmux)
            codes.append(raised.value.code)

            path = _write_transcript(machine)
            await _closed_prior(store, path, host="other-host")
            with pytest.raises(VerbError) as raised:
                await ctl._resolve_resume_target(msg, "localhost", tmux)
            codes.append(raised.value.code)
        finally:
            store.stop()

        live_store = Store(":memory:")
        live_store.start()
        try:
            await live_store.open_session(
                "localhost", "v2-live", provider="claude",
                claude_session_id=RESUME_ID, jsonl_path=str(path),
            )
            tmux.alive.add("v2-live")
            ctl = SpawnCtl(
                live_store,
                assemble_sessions(live_store, tmux=tmux, local_host="localhost"),
                tmux=tmux,
                machine=machine,
            )
            with pytest.raises(VerbError) as raised:
                await ctl._resolve_resume_target(msg, "localhost", tmux)
            codes.append(raised.value.code)
        finally:
            live_store.stop()
        return codes

    assert asyncio.run(_go()) == [
        "resume_transcript_not_found",
        "resume_foreign_target",
        "resume_target_host_mismatch",
        "resume_session_already_live",
    ]


def test_retained_row_resume_reuses_identity_and_descriptive_metadata(tmp_path: Path) -> None:
    async def _go() -> tuple[dict, list[str]]:
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            prior = await _closed_prior(store, path)
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            await ctl.spawn(
                {
                    "provider": "claude", "model": "claude-fable-5-1",
                    "effort": "high", "resume_session_id": RESUME_ID,
                    "request_id": "resume-retained",
                    "objective": "A caller must not replace retained metadata",
                },
                "localhost",
            )
            row = await store.fetch_session("localhost", "v2-original-fable")
            assert row is not None
            assert row["created_at"] != prior["created_at"]
            return row, commands
        finally:
            store.stop()

    row, commands = asyncio.run(_go())
    assert row["status"] == "open"
    assert row["claude_session_id"] == RESUME_ID
    assert row["title"] == "Fable Altum"
    assert row["objective"] == "Preserve the original client-flow discussion"
    assert row["role"] == "lead"
    assert row["no_watch"] is True
    assert len(commands) == 1
    assert f"--resume {RESUME_ID}" in commands[0]
    assert "--session-id" not in commands[0]


@pytest.mark.parametrize("parent_state", ["closed", "missing", "open"])
@pytest.mark.parametrize("actor", ["restore", "manual", "manual_top_level", "forged_actor", "forged_generation"])
def test_only_internal_restore_normalizes_a_preserved_unavailable_parent(tmp_path, parent_state, actor):
    async def run():
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            prior = await _closed_prior(store, path)
            parent_sid = "localhost:historical-parent"
            if parent_state != "missing":
                parent = await store.open_session("localhost", "historical-parent", pane_status="pane_alive")
                if parent_state == "closed":
                    await store.mark_closed("localhost", "historical-parent", closed_at="2026-10-08T00:00:00Z",
                                            pane_status="pane_dead", expected_generation=parent["session_generation"])
            def seed(conn):
                conn.execute("UPDATE sessions SET parent_stream_id=?,visibility='hidden' "
                             "WHERE host='localhost' AND session_name='v2-original-fable'", (parent_sid,))
                conn.commit()
            await store.submit(seed)
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            msg = dict(provider="claude", model="claude-fable-5-1", effort="high",
                       resume_session_id=RESUME_ID, request_id="parent-resume")
            if actor in {"restore", "forged_actor", "forged_generation"}:
                msg.update(_auth_context={"service_authenticated": True, "service_actor": "daemon:scheduler"},
                           _session_generation="f" * 32)
                if actor == "forged_actor":
                    msg["_auth_context"]["service_actor"] = "operator"
                if actor == "forged_generation":
                    msg["_session_generation"] = "not-a-generation"
            if actor == "manual_top_level":
                msg["parent_stream_id"] = None
            success = parent_state == "open" or actor == "restore"
            if not success:
                with pytest.raises(VerbError, match="not an open parent") as caught:
                    await ctl.spawn(msg, "localhost")
                assert caught.value.code == "spawn_parent_closed"
                assert not commands
                assert await store.restore_audit_rows() == []
                return
            await ctl.spawn(msg, "localhost")
            row = await store.fetch_session("localhost", "v2-original-fable")
            assert row["parent_stream_id"] == (parent_sid if parent_state == "open" else None)
            assert row["visibility"] == "hidden"
            assert row["claude_session_id"] == RESUME_ID
            assert len(commands) == 1
            audits = [a for a in await store.restore_audit_rows() if a["event"] == "parent_closed_resume_top_level"]
            assert len(audits) == int(parent_state != "open")
            if audits:
                detail = json.loads(audits[0]["detail_json"])
                assert detail["previous_parent"] == parent_sid
                assert detail["reason"] == parent_state
                assert detail["previous_generation"] == prior["session_generation"]
                assert detail["new_generation"] == "f" * 32
                assert detail["stream_id"] == "localhost:v2-original-fable"
                assert detail["actor"] == "daemon:scheduler"
        finally:
            store.stop()
    asyncio.run(run())


def test_service_generation_without_resume_cannot_promote_a_new_child(tmp_path):
    async def run():
        machine = _machine(tmp_path)
        store = Store(":memory:")
        store.start()
        try:
            parent = await store.open_session("localhost", "historical-parent", pane_status="pane_alive")
            await store.mark_closed("localhost", "historical-parent", closed_at="2026-10-08T00:00:00Z",
                                    pane_status="pane_dead", expected_generation=parent["session_generation"])
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            with pytest.raises(VerbError) as caught:
                await ctl.spawn({"provider": "claude", "model": "claude-fable-5-1", "effort": "high",
                                 "session_name": "new-child", "parent_stream_id": "localhost:historical-parent",
                                 "request_id": "new-child-service", "_session_generation": "a" * 32,
                                 "_auth_context": {"service_authenticated": True, "service_actor": "daemon:scheduler"}},
                                "localhost")
            assert caught.value.code == "spawn_parent_closed"
            assert not commands
            assert not await store.restore_audit_rows()
        finally:
            store.stop()
    asyncio.run(run())


def test_resume_normalizes_legacy_daff_visibility_after_preserving_metadata(monkeypatch, tmp_path):
    import shlex

    monkeypatch.setenv("PENTACLE_ASSISTANT_DAFF_ROLE", "partner-assistant")

    async def run():
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            prior = await _closed_prior(store, path)
            await store.update_session("localhost", prior["session_name"],
                                       role="partner-assistant", visibility="default")
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            result = await ctl.spawn({"provider": "claude", "model": "claude-opus-5-5", "effort": "medium",
                                      "resume_session_id": RESUME_ID, "request_id": "resume-hidden-partner"}, "localhost")
            row = sessions.get(result["stream_id"])
            assert row["visibility"] == "hidden"
            assert row["role"] == "partner-assistant"
            assert row["session_generation"] != prior["session_generation"]
            assert row["claude_session_id"] == RESUME_ID
            assert len(commands) == 1
            assert launch.VISIBLE_SESSION_METADATA_INSTRUCTION not in shlex.split(commands[0])
        finally:
            store.stop()
    asyncio.run(run())


def test_resume_of_bound_primary_stream_persists_hidden(monkeypatch, tmp_path):
    import shlex
    from assistant_composite import AssistantComposite, AssistantCompositeConfig

    monkeypatch.delenv("PENTACLE_ASSISTANT_ROLE", raising=False)
    monkeypatch.delenv("PENTACLE_ASSISTANT_DAFF_ROLE", raising=False)

    async def run():
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            prior = await _closed_prior(store, path)
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            sessions.assistant.front_desk = AssistantComposite(store, config=AssistantCompositeConfig(
                enabled=True, stream_id="fixture-chat:assistant",
                direct_primary_stream_id=f"localhost:{prior['session_name']}",
                direct_primary_generation=str(prior["session_generation"])))
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            assert prior["visibility"] == "default"
            result = await ctl.spawn({"provider": "claude", "model": "claude-opus-5-5", "effort": "medium",
                                      "resume_session_id": RESUME_ID, "request_id": "resume-bound-fd"}, "localhost")
            row = sessions.get(result["stream_id"])
            assert row["visibility"] == "hidden"
            assert row["session_generation"] != prior["session_generation"]
            assert len(commands) == 1
            assert launch.VISIBLE_SESSION_METADATA_INSTRUCTION not in shlex.split(commands[0])
        finally:
            store.stop()
    asyncio.run(run())


def test_purged_row_fallback_uses_normal_lifecycle_and_surfaces_history(tmp_path: Path) -> None:
    async def _go() -> tuple[str, dict, str]:
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            reply = await ctl.spawn(
                {
                    "provider": "claude", "model": "claude-fable-5-1",
                    "effort": "high", "resume_session_id": RESUME_ID,
                    "request_id": "resume-purged", "objective": "Restore a retained transcript",
                },
                "localhost",
            )
            name = reply["stream_id"].split(":", 1)[1]
            row = await store.fetch_session("localhost", name)
            assert row is not None
            return name, row, commands[0]
        finally:
            store.stop()

    name, row, command = asyncio.run(_go())
    assert name == f"v2-resume-{RESUME_ID}"
    assert row["status"] == "open"
    assert row["claude_session_id"] == RESUME_ID
    assert row["title"] is None and row["parent_stream_id"] is None
    assert f"--resume {RESUME_ID}" in command

    satellite = Satellite(SatelliteConfig(
        host="localhost", checkout=str(tmp_path), history_bytes=-1,
        max_events_per_pass=20, max_read_bytes=1_000_000,
    ))
    events, _offsets, _capped = satellite._collect({
        name: _DiscoveredPane(
            session_name=name, provider="claude", transcript_path=row["jsonl_path"], pane_pid=4321,
        ),
    })
    assert ("USER", "Discuss the Fable Altum client flow.") in {
        (event["kind"], event["text"]) for event in events
    }
    assert ("ASSIST_TEXT", "The original context is available.") in {
        (event["kind"], event["text"]) for event in events
    }


def test_concurrent_resume_admits_only_one_native_launch(tmp_path: Path) -> None:
    async def _go() -> tuple[list[object], int]:
        machine = _machine(tmp_path)
        _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            base = {
                "provider": "claude", "model": "claude-fable-5-1",
                "effort": "high", "resume_session_id": RESUME_ID,
                "objective": "Restore the original transcript",
            }
            results = await asyncio.gather(
                ctl._spawn_guarded({**base, "request_id": "resume-a"}, "localhost"),
                ctl._spawn_guarded({**base, "request_id": "resume-b"}, "localhost"),
                return_exceptions=True,
            )
            return results, len(commands)
        finally:
            store.stop()

    results, launch_count = asyncio.run(_go())
    assert launch_count == 1
    assert sum(isinstance(result, dict) and result.get("ok") for result in results) == 1
    errors = [result for result in results if isinstance(result, VerbError)]
    assert len(errors) == 1 and errors[0].code == "resume_session_already_live"


@pytest.mark.parametrize("known", ["native_session_id", "generation", None])
def test_a_refusal_reported_after_the_check_stops_the_resume_at_its_claim(tmp_path: Path, monkeypatch, known) -> None:
    async def _go() -> tuple[str | None, int]:
        machine = _machine(tmp_path)
        _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            row = await sessions.open("localhost", "earlier", provider="claude", claude_session_id=RESUME_ID)
            run = {"native_session_id": RESUME_ID, "generation": row["session_generation"]}
            await store.mark_closed("localhost", "earlier", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                    expected_generation=run["generation"])
            resolve = ctl._resolve_resume_target

            async def then_refused(*args):
                target = await resolve(*args)
                if known:
                    await store.submit(lambda conn: (agent_refusals.insert(
                        conn, incident="incident-1", stream_id="localhost:earlier", refused_at="2099-01-01T00:00:00Z",
                        **{known: run[known]}), conn.commit()))
                return target
            monkeypatch.setattr(ctl, "_resolve_resume_target", then_refused)
            try:
                await ctl._spawn_guarded({"provider": "claude", "model": "claude-fable-5-1", "effort": "high", "request_id": "resume-a",
                                          "resume_session_id": RESUME_ID, "objective": "Restore the transcript"}, "localhost")
            except VerbError as exc:
                return exc.code, len(commands)
            return None, len(commands)
        finally:
            store.stop()

    assert asyncio.run(_go()) == (("agent_refused_no_resume", 0) if known else (None, 1))


def test_cross_controller_loser_cannot_overwrite_winner_token(tmp_path: Path) -> None:
    async def _go() -> tuple[list[object], list[tuple[str, bytes]]]:
        machine = _machine(tmp_path)
        _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            tmux = ResumeTmux()
            sessions_a = assemble_sessions(store, tmux=tmux, local_host="localhost")
            sessions_b = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl_a = SpawnCtl(store, sessions_a, tmux=tmux, machine=machine)
            ctl_b = SpawnCtl(store, sessions_b, tmux=tmux, machine=machine)
            winner_entered = asyncio.Event()
            release_winner = asyncio.Event()

            async def _winner_fenced(
                host, name, request_id, _command, _brief, _ready_marker, _msg, created,
                _creation_uncertain, open_fields, _resolution, _tmux, delivery_receipt,
                _nonce="", *, admission=None, attempt=0, total_attempts=1,
            ):
                del attempt, total_attempts
                winner_entered.set()
                await release_winner.wait()
                created[0] = True
                tmux.alive.add(name)
                session = await sessions_a.open(
                    host, name, **open_fields, pane_pid="4321",
                    pane_status="pane_alive", fence=request_id,
                )
                return {
                    "type": "spawn.ok", "ok": True, "stream_id": f"{host}:{name}",
                    "state": "ready", "session": session,
                    "initial_prompt_delivery": delivery_receipt,
                }

            ctl_a._spawn_fenced = _winner_fenced  # type: ignore[method-assign]
            base = {
                "provider": "claude", "model": "claude-fable-5-1",
                "effort": "high", "resume_session_id": RESUME_ID,
                "objective": "Restore the original transcript",
            }
            winner = asyncio.create_task(ctl_a._spawn_guarded(
                {**base, "request_id": "cross-controller-winner"}, "localhost",
            ))
            await winner_entered.wait()
            loser = await asyncio.gather(
                ctl_b._spawn_guarded(
                    {**base, "request_id": "cross-controller-loser"}, "localhost",
                ),
                return_exceptions=True,
            )
            release_winner.set()
            winner_result = await winner
            return [winner_result, *loser], list(tmux.staged)
        finally:
            store.stop()

    results, staged = asyncio.run(_go())
    assert isinstance(results[0], dict) and results[0]["ok"] is True
    assert isinstance(results[1], VerbError)
    assert results[1].code == "stream_id_unavailable"
    assert len(staged) == 1
    assert staged[0][0].endswith(".token") and staged[0][1]


def test_launch_failure_releases_resume_reservation_for_new_request(tmp_path: Path) -> None:
    async def _go() -> tuple[list[dict], dict, int]:
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            await _closed_prior(store, path)
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            attempts = 0

            async def _spawn_fenced(
                host, name, request_id, _command, _brief, _ready_marker, _msg, created,
                _creation_uncertain, open_fields, _resolution, _tmux, delivery_receipt,
                _nonce="", *, admission=None, attempt=0, total_attempts=1,
            ):
                nonlocal attempts
                del attempt, total_attempts
                attempts += 1
                if attempts == 1:
                    raise VerbError("tmux_create_failed", "synthetic launch failure")
                created[0] = True
                tmux.alive.add(name)
                session = await sessions.open(
                    host, name, **open_fields, pane_pid="4321",
                    pane_status="pane_alive", fence=request_id,
                )
                return {
                    "type": "spawn.ok", "ok": True, "stream_id": f"{host}:{name}",
                    "state": "ready", "session": session,
                    "initial_prompt_delivery": delivery_receipt,
                }

            ctl._spawn_fenced = _spawn_fenced  # type: ignore[method-assign]
            base = {
                "provider": "claude", "model": "claude-fable-5-1",
                "effort": "high", "resume_session_id": RESUME_ID,
                "objective": "Restore the original transcript",
            }
            with pytest.raises(VerbError) as raised:
                await ctl._spawn_guarded({**base, "request_id": "failed-launch"}, "localhost")
            assert raised.value.code == "tmux_create_failed"
            after_failure = await store.reservations(include_expired=True)
            reply = await ctl._spawn_guarded(
                {**base, "request_id": "replacement-launch"}, "localhost",
            )
            return after_failure, reply, attempts
        finally:
            store.stop()

    reservations, reply, attempts = asyncio.run(_go())
    assert reservations == []
    assert reply["ok"] is True and reply["stream_id"] == "localhost:v2-original-fable"
    assert attempts == 2


class _StateTmux(ResumeTmux):
    """ResumeTmux whose tri-state liveness probe is scripted."""

    def __init__(self, state: str) -> None:
        super().__init__()
        self.state = state

    async def session_state(self, name: str) -> str:
        return self.state


async def _open_prior(store: Store, path: Path) -> dict:
    row = await store.open_session(
        "localhost", "v2-original-fable", provider="claude",
        claude_session_id=RESUME_ID, jsonl_path=str(path), role="lead",
        title="Fable Altum", objective="Preserve the original discussion",
        objective_source="explicit",
    )
    assert row is not None
    return row


def test_open_row_with_confirmed_gone_pane_resumes_same_stream(tmp_path: Path) -> None:
    """Host reboot: the row is still open but the pane is proven gone."""
    async def _go() -> tuple[dict, dict, dict, list[str]]:
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            prior = await _open_prior(store, path)
            tmux = _StateTmux("gone")
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine)
            commands = _install_successful_spawn(ctl, sessions, tmux)
            await ctl.spawn(
                {
                    "provider": "claude", "model": "claude-fable-5-1",
                    "effort": "high", "resume_session_id": RESUME_ID,
                    "request_id": "resume-after-reboot", "objective": "x",
                },
                "localhost",
            )
            row = await store.fetch_session("localhost", "v2-original-fable")
            audit = (await store.submit(lambda conn: [dict(r) for r in conn.execute(
                "SELECT * FROM v2_close_audit WHERE session_name='v2-original-fable'"
            )]))[0]
            return prior, row, audit, commands
        finally:
            store.stop()

    prior, row, audit, commands = asyncio.run(_go())
    assert row["status"] == "open" and row["title"] == "Fable Altum"
    assert row["session_generation"] != prior["session_generation"]
    assert audit["close_kind"] == "reconciler_dead"
    assert len(commands) == 1 and f"--resume {RESUME_ID}" in commands[0]


@pytest.mark.parametrize("state", ["alive", "unreachable"])
def test_open_row_without_death_proof_still_refuses_resume(tmp_path: Path, state: str) -> None:
    """Controls: a live pane, or lost contact, is never proof of death."""
    async def _go() -> tuple[str, str]:
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            await _open_prior(store, path)
            tmux = _StateTmux(state)
            ctl = SpawnCtl(
                store, assemble_sessions(store, tmux=tmux, local_host="localhost"),
                tmux=tmux, machine=machine,
            )
            with pytest.raises(VerbError) as raised:
                await ctl._resolve_resume_target(
                    {"provider": "claude", "resume_session_id": RESUME_ID},
                    "localhost", tmux,
                )
            row = await store.fetch_session("localhost", "v2-original-fable")
            return raised.value.code, row["status"]
        finally:
            store.stop()

    assert asyncio.run(_go()) == ("resume_session_already_live", "open")


@pytest.mark.parametrize("case", ["parent", "operator", "grant_changed", "assignment_changed"])
def test_top_level_resume_keeps_reviewer_parent_grant(tmp_path, monkeypatch, case):
    from test_release_accountability import IDS, _bind, _catalog
    from work_attendance import release_ids

    async def run():
        machine = _machine(tmp_path)
        path = _write_transcript(machine)
        store = Store(":memory:")
        store.start()
        try:
            tmux = ResumeTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
            ctl = SpawnCtl(store, sessions, tmux=tmux, machine=machine, specs=_catalog(tmp_path, monkeypatch))
            commands = _install_successful_spawn(ctl, sessions, tmux)
            name, spec = "v2-original-fable", IDS[0]
            parent = await store.open_session("localhost", "parent", role="lead", pane_status="pane_alive")
            auth = {"token_verified": True, "stream_id": "localhost:parent",
                    "session_generation": parent["session_generation"]}
            binding = await _bind(ctl, {"role": "qa", "parent_stream_id": auth["stream_id"],
                                        "spec_id": spec, "_auth_context": auth}, "localhost", name)
            grant, = binding["spec_binding_provenance"]
            assert grant["grantor_class"] == "parent"
            prior = await store.open_session("localhost", name, provider="claude", role="qa",
                                             parent_stream_id=auth["stream_id"], claude_session_id=RESUME_ID,
                                             jsonl_path=str(path), **binding)
            await store.mark_closed("localhost", name, closed_at="2026-09-15T00:00:00Z",
                                    pane_status="pane_dead", expected_generation=prior["session_generation"])
            msg = dict(provider="claude", model="claude-fable-5-1", effort="high",
                       resume_session_id=RESUME_ID, request_id="reviewer-resume", spec_id=spec,
                       parent_stream_id=None, _auth_context=auth)
            if case == "operator":
                msg["_auth_context"] = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
            if case.endswith("_changed"):
                record = store.record_spawn_intent

                async def changed(*args, **kwargs):
                    if case == "grant_changed":
                        other = {**grant, "granting_principal": "localhost:other"}
                        fields = {"spec_ids": [spec], "spec_binding_provenance": [other]}
                    else:
                        fields = {"assigned_spec_id": ""}
                    await store.update_session("localhost", name, **fields)
                    return await record(*args, **kwargs)

                monkeypatch.setattr(store, "record_spawn_intent", changed)
                with pytest.raises(VerbError) as caught:
                    await ctl.spawn(msg, "localhost")
                assert caught.value.code == "spec_source_changed"
                assert not commands
                row = await store.fetch_session("localhost", name)
                assert row["status"] == "closed" and row["session_generation"] == prior["session_generation"]
                if case == "grant_changed":
                    assert row["spec_binding_provenance"][0]["granting_principal"] == "localhost:other"
                else:
                    assert row["assigned_spec_id"] == ""
                return
            await ctl.spawn(msg, "localhost")
            row = await store.fetch_session("localhost", name)
            assert len(commands) == 1 and row["session_generation"] != prior["session_generation"]
            assert row["parent_stream_id"] == auth["stream_id"] and row["role"] == "qa"
            assert row["assigned_spec_id"] == spec and not release_ids(row)
            held, = row["spec_binding_provenance"]
            assert all(held[key] == value for key, value in grant.items())
        finally:
            store.stop()

    asyncio.run(run())
