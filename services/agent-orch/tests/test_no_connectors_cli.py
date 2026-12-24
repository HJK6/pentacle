"""`--no-connectors` on the command line: what is sent, and only to a daemon that knows it."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import websockets

from agent_orch import cli
from agent_orch.config import Config

SPAWN = ["spawn", "--provider", "claude", "--model", "claude-opus-5-5", "--effort", "high", "--top-level",
         "--objective", "Fixture work"]


@pytest.fixture
def sent(monkeypatch, tmp_path):
    captured = []

    async def fake(_config, payload, timeout):
        captured.append(dict(payload))
        return {"type": "spawn.ok", "ok": True, "stream_id": "host-a:child"}

    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "", "host-a", tmp_path))
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "host-a:leader")
    monkeypatch.setattr(cli, "spawn_once", fake)
    monkeypatch.setattr(cli, "schedule_once", fake)
    return captured


def test_option_is_sent_with_a_start(sent):
    cli.main(SPAWN)
    cli.main([*SPAWN, "--no-connectors"])
    plain, off = sent
    assert "no_connectors" not in plain and off["no_connectors"] is True and plain["type"] == off["type"] == "spawn"


@pytest.mark.parametrize("argv", [
    [*SPAWN, "--delay", "3h"], [*SPAWN, "--at", "2030-05-20T20:05:00+00:00", "--allow-far-future"], ["spawn", "--handoff", "--delay", "3h"],
    ["schedule", "recurring", "add", "--name", "Nightly", "--every", "daily", "--at-time", "02:00", "--provider", "claude",
     "--model", "claude-opus-5-5", "--effort", "high", "--spec-id", "spec_example__work", "--objective", "Nightly",
     "--initial-prompt", "Run it."],
], ids=["delay", "at", "handoff", "recurring"])
def test_schedule_with_the_option_is_refused_in_words(sent, capsys, argv):
    assert cli.main([*argv, "--no-connectors"]) == 2
    assert sent == []
    err = capsys.readouterr().err
    assert "a seat without account tools cannot be started by a schedule" in err and "nothing was sent" in err


@pytest.mark.parametrize("key", [[], ["--idempotency-key", "old-key"], ["--request-id", "old-key"], ["--idempotency-key", "new-key"]],
                         ids=["none", "same", "same_request", "new"])
def test_older_saved_handoff_never_drops_the_option(sent, monkeypatch, tmp_path, capsys, key):
    monkeypatch.setattr(cli, "_handoff_source_row", lambda *_a, **_k: {
        "stream_id": "host-a:leader", "provider": "claude", "effective_model": "claude-opus-5-5", "effective_effort": "high"})
    saved = {"type": "spawn", "handoff": True, "handoff_from_stream_id": "host-a:leader", "idempotency_key": "old-key"}
    # An older client saved no digest of what was asked.
    cli._write_handoff_entry(Config("ws://test", "", "host-a", tmp_path), "host-a:leader",
                             {"source_stream_id": "host-a:leader", "payload": saved})
    status = cli.main(["spawn", "--handoff", *key, "--no-connectors"])
    if key[-1:] == ["new-key"]:
        assert status == 0 and sent[0]["no_connectors"] is True and sent[0]["idempotency_key"] == "new-key"
        return
    assert status == 1 and sent == []
    err = capsys.readouterr().err
    assert "does not carry --no-connectors; nothing was sent" in err and "new --idempotency-key" in err
    # Without the option the older request is repeated exactly.
    assert cli.main(["spawn", "--handoff"]) == 0
    assert {name: value for name, value in sent[0].items() if name != "request_id"} == saved


def test_option_is_part_of_the_default_key_and_leaves_other_keys_alone(sent):
    for argv in (SPAWN, SPAWN, [*SPAWN, "--no-connectors"]):
        cli.main(argv)
    first, again, off = (payload["idempotency_key"] for payload in sent)
    assert first == again != off


def test_an_unused_option_is_not_an_argument(tmp_path):
    # A stored handoff's intent covers every parsed argument, so a new default
    # would turn its exact retry into a changed request.
    parse = cli.build_parser().parse_args
    assert not hasattr(parse(["spawn", "--handoff"]), "no_connectors")
    assert cli._handoff_intent(parse(["spawn", "--handoff"])) != cli._handoff_intent(
        parse(["spawn", "--handoff", "--no-connectors"]))


@pytest.mark.parametrize("known", [True, False])
def test_request_is_sent_only_to_a_daemon_that_knows_the_option(monkeypatch, tmp_path: Path, capsys, known):
    frames = []

    async def handler(ws):
        async for raw in ws:
            frame = json.loads(raw)
            frames.append(frame)
            if frame["type"] == "hello":
                asked = (frame.get("capabilities") or {}).get("seat_no_connectors_v1") is True
                await ws.send(json.dumps({"type": "ready", "snapshot": False,
                                          **({"capabilities": {"seat_no_connectors_v1": True}} if known and asked else {})}))
                continue
            await ws.send(json.dumps({"type": "spawn.ok", "ok": True, "request_id": frame["request_id"],
                                      "stream_id": "host-a:child"}))

    async def run(args):
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            monkeypatch.setattr(cli, "load_config", lambda: Config(url, "tok", "host-a", tmp_path))
            monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "host-a:leader")
            return await asyncio.to_thread(cli.main, args)

    status = asyncio.run(run([*SPAWN, "--no-connectors"]))
    starts = [frame for frame in frames if frame["type"] == "spawn"]
    if known:
        assert status == 0 and [frame["no_connectors"] for frame in starts] == [True]
    else:
        assert status == 1 and starts == [] and len(frames) == 1
        assert "no_connectors_unsupported_daemon" in capsys.readouterr().out
    # Without the option nothing is asked.
    frames.clear()
    asyncio.run(run(SPAWN))
    assert "capabilities" not in frames[0] and len(frames) == 2
