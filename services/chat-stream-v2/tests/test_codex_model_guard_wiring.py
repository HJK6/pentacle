"""The guard at its real connections: a satellite's push, a spawn and the heartbeat timer."""

import asyncio
import json
from pathlib import Path
import sqlite3
import types

import pytest

import agent_stop
import codex_guard
from codex_guard_world import AGENT, HOST, NATIVE, PEER, Terminal, World, message, play, turn
from event_push import EventPush
import satellite
from sessions import VerbError
from spawnctl import SpawnCtl
from test_satellite_recovery import _Wire
from tools import desk_heartbeat

SHA, OTHER = "a" * 40, "b" * 40
LUNA = ("gpt-6-luna", "low")


class Peer:
    """The real satellite against the real push handler of the service."""

    def __init__(self, world, secret="host-secret"):
        async def broadcast(_frame):
            pass

        async def shared():
            return "shared"
        self.world = world
        self.sink = EventPush(world.store, broadcast, None, recent_limit=500, host_secrets={PEER: "host-secret"})
        self.sink._secret, self.sink.codex_guard = shared, world.guard
        self.wire = _Wire(self.sink)
        self.satellite = satellite.Satellite(satellite.SatelliteConfig(
            host=PEER, checkout=str(world.tmp), no_autoupdate=True, push_secret="shared", host_secret=secret,
            held_span_path=str(world.tmp / "held.json"), chat_checkpoint_path=str(world.tmp / "chat.json")))
        self.satellite.sha = SHA
        self.panes = {"agent": satellite._DiscoveredPane("agent", "codex", str(world.transcript), pane_pid=42)}

    async def push(self):
        self.satellite._usage_fences = {self.world.agent: (await self.sink._usage_fences(PEER))[0]}
        events, high_water, _ = self.satellite._collect(self.panes)
        ack = await self.satellite._push(self.wire, events, high_water)
        self.satellite._apply_ack(ack, high_water)
        return ack

    async def serve(self):
        while True:
            await self.push()
            await asyncio.sleep(0.02)


def on_peer(tmp_path, scenario, **peer):
    async def run(world):
        await world.store.put("event_push.target_sha", SHA)
        await scenario(world, Peer(world, **peer))
    play(tmp_path, run, host=PEER)


def test_a_push_of_the_satellite_stops_the_agent_and_answers_a_request(tmp_path) -> None:
    async def scenario(world, peer):
        tmux = Terminal(world, PEER)
        world.write(turn("gpt-6.3-astra"))
        ack = await peer.push()
        assert ack["type"] == "event.push.ok" and ack["model_guard"]["places"][world.agent]["source"]["session"] == NATIVE
        serving = asyncio.create_task(peer.serve())
        try:
            await tmux.paste("agent", "work")
            assert (await world.report("clean"))["type"] == "report.ok"
            world.write(turn(*LUNA))
            with pytest.raises(VerbError) as error:
                await world.report("changed")
        finally:
            serving.cancel()
        with pytest.raises(VerbError, match="It is stopped"):
            await tmux.paste("agent", "work")
        assert error.value.code == agent_stop.NOT_ACCEPTED and tmux.effects == ["paste-buffer", "Enter"]
        assert world.stop()["stop_cause"] == agent_stop.MODEL
    on_peer(tmp_path, scenario)


@pytest.mark.parametrize("host", [HOST, PEER], ids=["this_host", "peer"])
def test_the_start_of_a_real_transcript_proves_the_model_once_it_is_named(tmp_path, monkeypatch, host) -> None:
    """The first records of Codex 0.177.3. Four of them mention the model, two state what the turn runs on."""
    lines = (Path(__file__).parent / "fixtures" / "codex_rollout_start.jsonl").read_text().splitlines(True)
    named = next(n for n, line in enumerate(lines) if json.loads(line)["type"] == "turn_context")
    monkeypatch.setattr(codex_guard, "WAIT_S", 1.0)

    async def scenario(world, peer=None):
        world.transcript.write_text("".join(lines[:named]))
        if peer:
            await peer.push()
        serving = asyncio.create_task(peer.serve() if peer else asyncio.sleep(0))
        try:
            with pytest.raises(VerbError) as error:
                await world.report()
            assert (error.value.code, error.value.extra["reason"]) == (agent_stop.TRY_AGAIN, "model_not_seen")
            world.raw("".join(lines[named:]))
            assert (await world.report())["type"] == "report.ok" and world.stop() is None
        finally:
            serving.cancel()
    if host == PEER:
        on_peer(tmp_path, scenario)
    else:
        play(tmp_path, scenario)


@pytest.mark.parametrize("host", [HOST, PEER], ids=["this_host", "peer"])
def test_a_resumed_run_proves_nothing_before_its_own_records(tmp_path, monkeypatch, host) -> None:
    """It goes on in the file of a run that was stopped on another model."""
    monkeypatch.setattr(codex_guard, "WAIT_S", 1.0)

    async def scenario(world, peer=None):
        world.write(turn(*LUNA))
        await (peer.push() if peer else world.guard.catch_up(world.agent))
        assert world.stop()["stop_cause"] == agent_stop.MODEL
        row = await world.store.fetch_session(host, "agent")
        await world.store.mark_closed(host, "agent", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                      expected_generation=row["session_generation"])
        await world.codex(pane_pid="77")
        if peer:
            peer.panes = {"agent": satellite._DiscoveredPane("agent", "codex", str(world.transcript), pane_pid=77)}
        serving = asyncio.create_task(peer.serve() if peer else asyncio.sleep(0))
        try:
            for record in (message(1), turn("gpt-6.3-astra", None)):
                world.write(record)
                with pytest.raises(VerbError) as error:
                    await world.report()
                assert (error.value.code, error.value.extra["reason"]) == (agent_stop.TRY_AGAIN, "model_not_seen")
                assert await world.reports() == []
            world.write(turn("gpt-6.3-astra"))
            assert (await world.report())["type"] == "report.ok" and await world.reports() == ["r1"]
        finally:
            serving.cancel()
    if host == PEER:
        on_peer(tmp_path, scenario)
    else:
        play(tmp_path, scenario)


@pytest.mark.parametrize("cut_before", [False, True], ids=["whole_file", "cut_not_told_yet"])
def test_a_new_run_on_a_peer_starts_with_a_file_of_its_own(tmp_path, monkeypatch, cut_before) -> None:
    """Its transcript is shorter than the last one of the same name. That is no cut."""
    monkeypatch.setattr(codex_guard, "WAIT_S", 1.0)

    async def scenario(world, peer):
        world.write(turn("gpt-6.3-astra"), *(message(n) for n in range(9)))
        await peer.push()
        if cut_before:
            world.transcript.write_text(world.transcript.read_text()[:-9])
            peer.satellite._collect(peer.panes)  # This push was lost.
        row = await world.store.fetch_session(PEER, "agent")
        await world.store.mark_closed(PEER, "agent", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                      expected_generation=row["session_generation"])
        await world.codex(pane_pid="77")
        world.transcript, native = tmp_path / "next.jsonl", "00000000-0000-4000-8000-000000000002"
        world.write({"type": "session_meta", "payload": {"id": native}}, turn("gpt-6.3-astra"))
        peer.panes = {"agent": satellite._DiscoveredPane("agent", "codex", str(world.transcript), pane_pid=77)}
        serving = asyncio.create_task(peer.serve())
        try:
            assert (await world.report())["type"] == "report.ok"
        finally:
            serving.cancel()
    on_peer(tmp_path, scenario)


def test_a_satellite_of_another_version_is_no_proof(tmp_path) -> None:
    async def scenario(world, peer):
        await peer.push()
        assert world.guard.heard(PEER)
        peer.satellite.sha = OTHER
        assert (await peer.push())["error"] == "satellite_version_mismatch"
        assert not world.guard.heard(PEER)
    on_peer(tmp_path, scenario)


def test_a_satellite_without_its_host_secret_is_no_proof(tmp_path) -> None:
    async def scenario(world, peer):
        await peer.push()
        assert "model_guard" not in peer.wire.frames[-1] and not world.guard.heard(PEER)
    on_peer(tmp_path, scenario, secret="")


def test_readings_without_a_valid_host_proof_are_refused(tmp_path) -> None:
    async def scenario(world, peer):
        await peer.push()
        world.guard.lost(PEER)
        for proof in (None, "invalid"):
            answer = await peer.sink.handle_push({**peer.wire.frames[-1], "source_host_proof": proof})
            assert answer["type"] != "event.push.ok" and not world.guard.heard(PEER)
    on_peer(tmp_path, scenario)


def test_the_local_reader_signals_growth_without_waiting(tmp_path) -> None:
    async def scenario(world):
        reads, release = [], asyncio.Event()

        async def slow(stream_id):
            reads.append(stream_id)
            await release.wait()
        world.guard.catch_up = slow
        for _ in range(3):
            assert world.guard.grown(AGENT) is None
            await asyncio.sleep(0)
        assert reads == [AGENT]
        release.set()
        await asyncio.gather(*world.guard._tasks)
        # What was written during the first reading is read once more, and nothing is left behind.
        assert reads == [AGENT, AGENT] and world.guard._growing == {}
    play(tmp_path, scenario)


@pytest.mark.parametrize("stopped", [False, True])
def test_a_spawn_asks_for_the_agents_it_depends_on(tmp_path, monkeypatch, stopped) -> None:
    async def scenario(world):
        tmux = Terminal(world)
        spawner = SpawnCtl(world.store, world.sessions, tmux=tmux)

        async def resolve(_message, _host, _name):
            return "provider", {}, {}
        monkeypatch.setattr(spawner, "_resolve_launch", resolve)

        async def created(*_args, **_kwargs):
            raise VerbError("end_of_fixture", "The process was started")
        monkeypatch.setattr(tmux, "new_session", _after(tmux.new_session, created))
        if stopped:
            world.write(turn(*LUNA))
            await world.guard.catch_up(AGENT)
        with pytest.raises(VerbError) as error:
            await spawner._spawn_impl({
                "type": "spawn", "objective": "Continue the work", "command": "provider", "host": HOST,
                "session_name": "successor", "request_id": "timed-start",
                "_auth_context": {**await world.auth(AGENT), "service_authenticated": True,
                                  "service_actor": "daemon:scheduler"}}, HOST)
        assert error.value.code == (agent_stop.STOPPED if stopped else "end_of_fixture")
        assert tmux.effects == ([] if stopped else ["new-session"])
    play(tmp_path, scenario)


@pytest.mark.parametrize("reader", ["silent", "other_version", "healthy"])
@pytest.mark.parametrize("resumed", [False, True])
def test_a_remote_codex_agent_starts_whatever_its_reader_does(tmp_path, monkeypatch, reader, resumed) -> None:
    async def scenario(world, peer):
        tmux = Terminal(world, PEER)

        class Hosts:
            def known(self, _host):
                return True

            async def ensure_reachable(self, _host, _what):
                return None

            def tmux_for(self, _host):
                return tmux
        spawner = SpawnCtl(world.store, world.sessions, tmux=Terminal(world), hosts=Hosts())
        started = asyncio.create_task(asyncio.sleep(0))
        launched = {"provider": "codex", "model": "gpt-6.3-astra", "effort": "high"}
        row = await world.store.fetch_session(HOST, "lead")
        if reader != "silent":
            await peer.push()
        if reader == "other_version":
            peer.satellite.sha = OTHER
            await peer.push()
        message = {"command": "", "_auth_context": {}}
        await started
        call = spawner._spawn_fenced(PEER, "worker", "request", "codex 'the task'", "the task", "", message, [False], [False],
                                     dict(row), {"resolved_launch_tuple": launched,
                                                 **({"_resumed_stream": f"{PEER}:worker"} if resumed else {})}, tmux, {})

        async def yes(*_args, **_kwargs):
            return True
        for name in ("owns_spawn_intent", "issue_remote_creation", "acknowledge_remote_creation"):
            monkeypatch.setattr(world.store, name, yes)
        monkeypatch.setattr(world.store.model_routing.launch, "effect", yes)

        async def bound(*_args, **_kwargs):
            raise VerbError("end_of_fixture", "The process was started")
        monkeypatch.setattr(spawner, "_commit_pane_bound", bound)
        with pytest.raises(VerbError) as error:
            await call
        assert error.value.code == "end_of_fixture" and "new-session" in tmux.effects
    on_peer(tmp_path, scenario)


def _after(first, then):
    async def both(*args, **kwargs):
        await first(*args, **kwargs)
        return await then(*args, **kwargs)
    return both


@pytest.mark.parametrize("stop_at", [None, "paste-buffer", "send-keys", "validation"])
def test_the_heartbeat_reads_the_stop_before_each_key(tmp_path, monkeypatch, stop_at) -> None:
    database = tmp_path / "service.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE v2_routing_integrity (stream_id TEXT, stop_cause TEXT, lifted_at TEXT)")
        conn.execute("INSERT INTO v2_routing_integrity VALUES ('fixture:desk', 'model', 'lifted before')")
    commands = []

    class Tmux:
        async def capture_checked(self, _name, timeout):
            return "[mark]" if "send-keys" in commands else ""

        async def run(self, *args, **_kwargs):
            commands.append(args[0])
            return 0, ""

        async def paste(self, _name, _text, reject_mode):
            for command in ("paste-buffer", "send-keys"):
                if command == stop_at:
                    with sqlite3.connect(database) as conn:
                        conn.execute("UPDATE v2_routing_integrity SET lifted_at=NULL")
                await self.run(command)

    class NativeWake:
        def __init__(self, _config):
            pass

        async def send(self, _event, _text):
            async def validate():
                if stop_at == "validation":
                    with sqlite3.connect(database) as conn:
                        conn.execute("UPDATE v2_routing_integrity SET lifted_at=NULL")
            return Tmux(), None, None, None, validate
    monkeypatch.setitem(desk_heartbeat.sys.modules, "delivery", types.SimpleNamespace(NativeWake=NativeWake))
    monkeypatch.setattr(desk_heartbeat.Checker, "modules", lambda *_: None)
    monkeypatch.setattr(desk_heartbeat, "activity", lambda _binding: (1, False))
    checker = desk_heartbeat.Checker({"tmux_bin": "tmux", "sessions_db": str(database)}, tmp_path)
    outcome = checker.paste({"stream_id": "fixture:desk", "session_name": "desk", "generation": "g"},
                            "beat [mark]", 1, lambda: None)
    assert (outcome, commands) == {
        None: (None, ["paste-buffer", "send-keys"]), "paste-buffer": ("agent_stopped", []), "validation": ("agent_stopped", []),
        "send-keys": ("agent_stopped", ["paste-buffer"])}[stop_at]
