"""Authenticated later-turn journey for issue 552.

A seat-token send enters the real Server dispatch, route resolver, Comms paste,
Codex fixture transcript, normal ingest and presence capture. Only the native
provider and tmux transport are test-owned. The same bytes are run on pinned
main and the repaired candidate.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import shlex
import sys
import time
from datetime import datetime, timezone

import pytest

from comms import Comms
from ingest import Ingest, _close_stream
from main import assemble_server, assemble_sessions
from mirror import Mirror
from outbound_notices import OutboundNoticeQueue
from presence import RemotePresence
from prockill import process_record
from spawnctl import SpawnCtl
from store import STREAM_TOKEN_HASH_VERSION, Store
from tell_proof import delivery_wire, send_proofs
from tmux_transport import Tmux


TOKEN = "issue552-fixture-parent-token"
PARENT = "fixture:parent"
CHILD = "fixture:codex-child"
GENERATION = "issue552-child-generation"


PROVIDER = r'''import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

rollout, resume = map(Path, sys.argv[1:])
with rollout.open("a", buffering=1) as output:
    def record(kind, payload):
        item = {"timestamp": datetime.now(timezone.utc).isoformat(), "type": kind, "payload": payload}
        print(json.dumps(item), file=output)

    record("session_meta", {"id": "issue552-native-session"})
    record("event_msg", {"type": "task_started", "turn_id": "issue552-turn"})
    print("OpenAI Codex\n› \n  codex", flush=True)
    for line in sys.stdin:
        text = line.rstrip("\r\n")
        if not text:
            continue
        if text.startswith("[from "):
            text += "\n" + sys.stdin.readline().rstrip("\r\n")
        record("response_item", {
            "type": "message", "id": "issue552-user", "role": "user",
            "content": [{"type": "input_text", "text": text}],
        })
        print("OpenAI Codex\n› \n  codex", flush=True)
        while not resume.exists():
            time.sleep(.01)
        record("response_item", {
            "type": "message", "id": "issue552-assistant", "role": "assistant",
            "content": [{"type": "output_text", "text": "Fixture output resumed."}],
        })
        print("OpenAI Codex\n› \n  codex", flush=True)
        for _ in sys.stdin:
            pass
        break
'''


class LocalPeer:
    remote_address = ("127.0.0.1", 23991)


class FixtureHosts:
    local_host = "fixture"

    def __init__(self, tmux):
        self.tmux = tmux

    def tmux_for(self, host):
        assert host == "fixture"
        return self.tmux

    def is_local(self, host):
        return host == "fixture"

    def is_online(self, _host):
        return True


async def wait_until(predicate, *, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return
        await asyncio.sleep(0.01)
    pytest.fail("fixture did not reach its expected state")


@pytest.mark.timeout(60)
@pytest.mark.parametrize("parent_after_restart", ["absent", "replaced"])
def test_issue552_authenticated_status_journey(
    tmp_path, isolated_tmux_env, parent_after_restart, record_property, monkeypatch,
):
    async def run():
        tmux = Tmux(isolated_tmux_env)
        hosts = FixtureHosts(tmux)
        name = CHILD.split(":", 1)[1]
        folder = tmp_path / ".codex" / "sessions"
        folder.mkdir(parents=True)
        rollout = folder / "issue552-rollout.jsonl"
        resume = tmp_path / "resume-fixture"
        stub = tmp_path / "issue552_codex_fixture.py"
        stub.write_text(PROVIDER)
        db = str(tmp_path / "issue552.sqlite3")
        store = Store(db)
        store.start()
        stop = asyncio.Event()
        tasks = []
        readers = []
        parent_stdin = tmp_path / "parent-input"
        parent_stdin.touch()
        parent_command = "exec cat >> " + shlex.quote(str(parent_stdin))
        try:
            await tmux.new_session("parent", parent_command)
            await tmux.new_session(
                name, "exec " + shlex.join([sys.executable, str(stub), str(rollout), str(resume)]),
            )
            await wait_until(lambda: rollout.exists() and len(rollout.read_text().splitlines()) >= 2)
            pid = await tmux.pane_pid(name)
            proc = await process_record(pid)
            assert proc
            parent = await store.open_session(
                "fixture", "parent", provider="codex", role="lead",
                session_generation="issue552-parent-generation",
                bootstrap_state="ready", pane_status="pane_alive",
            )
            assert parent
            await store.grant_stream_token(
                "fixture", "parent", hashlib.sha256(TOKEN.encode()).hexdigest(),
                STREAM_TOKEN_HASH_VERSION,
            )
            child = await store.open_session(
                "fixture", name, provider="codex", pane_pid=pid, pane_status="pane_alive",
                bootstrap_state="ready", session_generation=GENERATION,
                parent_stream_id=PARENT, jsonl_path=str(rollout),
                observer_binding={
                    "generation": GENERATION, "pane_pid": pid,
                    "pane_started_at": proc["start_id"],
                    "executable": shlex.split(proc["command"])[0],
                },
            )
            assert child
            sessions = assemble_sessions(store, tmux=tmux, local_host="fixture")
            await sessions.refresh()
            comms = Comms(store, sessions, SpawnCtl(store, sessions, tmux=tmux), hosts=hosts)
            server = assemble_server(
                store=store, sessions=sessions, comms=comms, hosts=hosts, local_host="fixture",
            )
            ingest = Ingest(store, sessions, tmux, server.broadcast, local_host="fixture", recent_limit=500)
            readers.append(ingest)
            comms.ingest = ingest
            comms.queue_map = ingest.queue_map
            comms.proof_wake = ingest.proof_wake
            outbound = OutboundNoticeQueue(store, comms)
            mirror = Mirror(store, sessions, tmux, server.broadcast, local_host="fixture")

            async def ingest_loop():
                while not stop.is_set():
                    await ingest.run_pass()
                    await asyncio.sleep(.01)

            await ingest.run_pass()
            await mirror.run_pass()
            tasks.append(asyncio.create_task(ingest_loop()))
            message = {
                "type": "send", "request_id": "issue552-authenticated-send",
                "stream_id": CHILD, "message": "Inspect the stalled-turn fixture.",
                "from_stream_id": PARENT, "stream_token": TOKEN,
            }
            reply = (await server._dispatch(json.dumps(message), websocket=LocalPeer()))[0]
            assert reply.get("type") == "send.result" and reply.get("submission_confirmed") is True, reply
            assert reply.get("to_stream_id") == CHILD, reply

            async def admitted_event_seen():
                tail = await store.fetch_session_event_tail(CHILD, limit=20)
                return any(item.get("kind") in {"USER", "TELL"} for item in tail)

            await wait_until(admitted_event_seen)
            events = await store.fetch_session_event_tail(CHILD, limit=20)
            assert events.session_generation == GENERATION
            admitted = next(item for item in events if item.get("kind") in {"USER", "TELL"})
            provenance = admitted.get("raw", {}).get("input_provenance") or {}
            assert provenance.get("verified") is True and provenance.get("kind") == "peer", admitted

            stop.set()
            await tasks.pop()
            receipt = await store.get_send_receipt(CHILD, message["request_id"])
            assert receipt and receipt["receipt_id"] == reply["receipt_id"], (receipt, reply)
            assert provenance["sender"] == PARENT and provenance["generation"] == parent["session_generation"], provenance
            assert receipt["delivery"] == "landed" and receipt["actor_trusted"]
            proofs = await store.submit(lambda conn: list(send_proofs(conn, CHILD, delivery_wire(admitted))))
            [proof] = [item["delivery"] for item, _ in proofs]
            assert proof["proof_generation"] == GENERATION
            assert proof["to_stream_id"] == CHILD
            assert proof["tell_id"] == "send:" + receipt["receipt_id"]
            record_property("send", json.dumps({
                "receipt_id": receipt["receipt_id"], "delivery": receipt["delivery"],
                "target": proof["to_stream_id"], "generation": proof["proof_generation"],
                "admitted_seq": admitted["daemon_seq"], "origin": provenance["kind"],
            }))

            clock = [int(time.monotonic()) + 1]
            monkeypatch.setattr("ingest.monotonic", lambda: clock[0])

            def make_presence():
                kwargs = {}
                if "monotonic" in inspect.signature(RemotePresence).parameters:
                    kwargs["monotonic"] = lambda: clock[0]
                if "outbound" in inspect.signature(RemotePresence).parameters:
                    kwargs["outbound"] = outbound
                actor = RemotePresence(sessions, hosts, **kwargs)
                actor.ingest = ingest
                return actor

            async def capture_at(second):
                clock[0] = start + second
                await ingest.run_pass()
                await presence.refresh_active_working()
                return sessions.get(CHILD) or {}

            async def read_status(label, expected_stall):
                inventory = await server._on_list_sessions({})
                child = next(item for item in inventory["active"] if item.get("stream_id") == CHILD)
                inspected = await server._on_inspect_stream({"stream_id": CHILD, "event_tail": 10})
                assert (child.get("turn_status") == "stalled") == expected_stall, child
                assert inspected["session"].get("turn_status") == child.get("turn_status")
                record_property(label, json.dumps({k: child.get(k) for k in (
                    "stream_id", "turn_status", "working", "session_generation",
                )}))

            async def observe_interval(label):
                for second in (0, 120, 240, 360, 480, 599):
                    row = await capture_at(second)
                    assert row.get("turn_status") != "stalled", (second, row)
                await read_status(label + "_599", False)
                await presence.observe_once(by_host={"fixture": [sessions.get(CHILD)]})
                await presence.capture_previews()
                clock[0] = start + 600
                await presence.capture_previews()
                assert sessions.get(CHILD).get("turn_status") != "stalled"
                await capture_at(600)
                await read_status(label + "_600", True)

            presence = make_presence()
            start = clock[0]
            await observe_interval("original")
            await presence.capture_previews()
            assert sessions.get(CHILD)["turn_status"] == "stalled"

            # Reopen the same database and reconstruct the actors, as on daemon restart.
            await store.mark_closed(
                "fixture", "parent", closed_at=datetime.now(timezone.utc).isoformat(),
                pane_status="pane_dead", expected_generation=parent["session_generation"],
            )
            await tmux.kill_session("parent")
            if parent_after_restart == "replaced":
                await tmux.new_session("parent", parent_command)
                replacement = await store.open_session(
                    "fixture", "parent", provider="codex", role="lead",
                    session_generation="replacement", bootstrap_state="ready", pane_status="pane_alive",
                )
                assert replacement["session_generation"] == "replacement"
            store.stop()
            store = Store(db)
            store.start()
            sessions = assemble_sessions(store, tmux=tmux, local_host="fixture")
            await sessions.refresh()
            comms = Comms(store, sessions, SpawnCtl(store, sessions, tmux=tmux), hosts=hosts)
            server = assemble_server(store=store, sessions=sessions, comms=comms, hosts=hosts, local_host="fixture")
            ingest = Ingest(store, sessions, tmux, server.broadcast, local_host="fixture", recent_limit=500)
            readers.append(ingest)
            outbound = OutboundNoticeQueue(store, comms)
            await ingest.run_pass()
            await Mirror(store, sessions, tmux, server.broadcast, local_host="fixture").run_pass()
            presence = make_presence()
            start = clock[0]
            await observe_interval(parent_after_restart)

            resume.write_text("resume")

            def assistant_record_exists():
                if not rollout.exists():
                    return False
                return any(
                    json.loads(line).get("payload", {}).get("id") == "issue552-assistant"
                    for line in rollout.read_text().splitlines()
                )

            await wait_until(assistant_record_exists)
            await ingest.run_pass()
            await capture_at(601)
            await read_status("recovered", False)
            tail = await store.fetch_session_event_tail(CHILD, limit=20)
            assert any(e.get("kind") == "ASSIST_TEXT" and "Fixture output resumed." in e.get("text", "") for e in tail)
            assert parent_stdin.read_bytes() == b""
            # Durable history remains readable after detachment or ingest disablement.
            detached = presence.ingest
            presence.ingest = None
            await presence.refresh_active_working()
            assert sessions.get(CHILD)["turn_status"] == "unknown"
            presence.ingest = detached
            notice_rows = await store.submit(lambda conn: conn.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE kind='silent_turn_stalled'",
            ).fetchone()[0])
            assert notice_rows == 0, notice_rows
            parent_events = await store.fetch_session_event_tail(PARENT, limit=20)
            assert not any(item.get("kind") in {"USER", "TELL"} for item in parent_events), parent_events
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for actor in readers:
                for state in actor._streams.values():
                    _close_stream(state)
            store.stop()

    asyncio.run(run())
