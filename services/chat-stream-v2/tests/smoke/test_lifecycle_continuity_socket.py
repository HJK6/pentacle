"""Lifecycle acceptance on an isolated socket, durable stores and real panes."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys

import pytest
import websockets

from hosts import Hosts
from mirror import _extract_live_state
from notify import Notify
from prockill import terminate_and_reap
from reconciler import SessionReconciler
from server import Server
from main import assemble_server
from sessions import Sessions
from main import assemble_sessions
from spawnctl import SpawnCtl
from store import Store, STREAM_TOKEN_HASH_VERSION
from tmux_transport import Tmux
from test_question_contract_d3 import _ask
from test_window_schedule_contract import RouteProbeSpecs
from work_lane_link import link_specs

HOST = "fixture-lifecycle"
SOURCE = HOST + ":source"
# Children are lane-linked commissions: a seat-token spawn names an assigned spec in an open lane.
SPEC = "spec_example__lifecycle_smoke"
COMMAND = "echo READY; echo '⏵⏵ bypass permissions'; echo '❯'; exec sleep 600"


@asynccontextmanager
async def daemon(tmp_path, *, with_reconciler=False, restart=False, keep_panes=False):
    store = Store(str(tmp_path / "sessions.db"))
    store.start()
    import thread_registry
    await store.submit(thread_registry.initialize)
    tmux = Tmux()
    sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
    ctl = SpawnCtl(store, sessions, tmux=tmux, specs=RouteProbeSpecs.rooted(tmp_path, SPEC))
    notify = Notify(str(tmp_path / "notifications.db"), sessions=sessions)
    ctl.consent_notify = notify
    server = assemble_server(host="127.0.0.1", port=0, store=store, sessions=sessions,
                    spawnctl=ctl, local_host=HOST)
    server.notify = notify
    server.handlers.update(notify.wire_handlers())
    # Match main.run: stale-question retirement must see the adopted rows.
    if restart:
        await sessions.refresh()
    await notify.start()
    async def closed(sid, *, session_generation=None, reason=""):
        await notify.expire_questions_for_closed_producer(sid, generation=session_generation)
    sessions.set_awaiter_resolver(closed)
    try:
        await link_specs(store, SPEC)
        token = "fixture-source-token"
        if not restart:
            await tmux.new_session("source", COMMAND)
            await sessions.open(HOST, "source", provider="claude",
                                effective_model="claude-sonnet-5", effective_effort="high")
            await store.grant_stream_token(HOST, "source", hashlib.sha256(token.encode()).hexdigest(),
                                           STREAM_TOKEN_HASH_VERSION)
        port = await server.bind()
        async with websockets.connect(f"ws://127.0.0.1:{port}") as socket:
            assert json.loads(await socket.recv())["type"] == "welcome"
            await socket.send(json.dumps({"type": "hello", "client": "lifecycle-smoke",
                                          "stream_token": token, "from_stream_id": SOURCE}))
            frames = [json.loads(await socket.recv()) for _ in range(2)]
            assert any(frame["type"] == "snapshot" for frame in frames)
            async def send_request(connection, request):
                await connection.send(json.dumps(request))
                async with asyncio.timeout(10):
                    while True:
                        frame = json.loads(await connection.recv())
                        if frame.get("request_id") == request["request_id"]:
                            return frame
            async def rpc(payload):
                request = {"from_stream_id": SOURCE, "stream_token": token, **payload}
                if request["from_stream_id"] == SOURCE:
                    return await send_request(socket, request)
                async with websockets.connect(f"ws://127.0.0.1:{port}") as successor_socket:
                    assert json.loads(await successor_socket.recv())["type"] == "welcome"
                    await successor_socket.send(json.dumps({"type": "hello", "client": "lifecycle-smoke",
                        "stream_token": request["stream_token"], "from_stream_id": request["from_stream_id"]}))
                    frames = [json.loads(await successor_socket.recv()) for _ in range(2)]
                    assert any(frame["type"] == "snapshot" for frame in frames)
                    return await send_request(successor_socket, request)
            fixture = (store, sessions, ctl, notify, rpc)
            if with_reconciler:
                server.reconciler = SessionReconciler(sessions, Hosts(local_host=HOST))
                fixture += (port, server.reconciler)
            yield fixture
    except BaseException:
        keep_panes = False
        raise
    finally:
        await server.close()
        pending = list(ctl._background_spawns)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        # Every pane belongs to the fixture socket. Read cleanup back even on RED.
        if not keep_panes:
            await tmux.run("kill-server")
            rc, _ = await tmux.run("list-sessions")
            assert rc != 0, "owned tmux server survived cleanup"
        await notify.stop()
        store.stop()


def spawn_payload(name, **fields):
    return {"type": "spawn", "host": HOST, "session_name": name, "command": COMMAND,
            "objective": "Disposable lifecycle acceptance", "request_id": "spawn-" + name,
            "idempotency_key": "spawn-" + name, **fields}


PANE_DRIVER = """
import io
from pathlib import Path
import runpy
import sys

provider, stub, fixtures = sys.argv[1:]
codex = runpy.run_path(stub)["main"]
for line in sys.stdin:
    state = line.strip()
    if provider == "codex":
        original_input = sys.stdin
        sys.stdin = io.StringIO(state + "\\n")
        codex()
        sys.stdin = original_input
    else:
        frame = "claude_v5_determining.txt" if state == "work" else "claude_idle_prompt.txt"
        if state == "idle":
            print("idle-line\\n" * 13, end="")
        print((Path(fixtures) / frame).read_text(), end="")
    print(f"D8_FRAME_{state}", flush=True)
"""


async def _open_self_close_seat(store, sessions, name, provider, flagged):
    smoke = Path(__file__).resolve().parent
    command = shlex.join([sys.executable, "-u", "-c", PANE_DRIVER, provider,
                         str(smoke / "mirror_stub.py"), str(smoke.parent / "fixtures/working_state")])
    await sessions.tmux.new_session(name, command)
    await sessions.open(HOST, name, parent_stream_id=SOURCE, provider=provider,
                        visibility="visible", self_close_on_completion=flagged)
    seat_token = "fixture-self-close-token"
    await store.grant_stream_token(HOST, name, hashlib.sha256(seat_token.encode()).hexdigest(),
                                   STREAM_TOKEN_HASH_VERSION)
    tmux = shlex.quote(os.environ["PATH"].split(os.pathsep)[0] + "/tmux")
    pipe = (f'while IFS= read -r line; do case "$line" in '
            f'*D8_FRAME_work*) {tmux} wait-for -S d8-work;; '
            f'*D8_FRAME_idle*) {tmux} wait-for -S d8-idle;; esac; done')
    rc, output = await sessions.tmux.run("pipe-pane", "-t", f"={name}:", pipe)
    assert rc == 0, output
    return seat_token


async def _set_pane_state(tmux, name, provider, state):
    rc, output = await tmux.run("send-keys", "-t", f"={name}:", state, "Enter")
    assert rc == 0, output
    rc, output = await tmux.run("wait-for", f"d8-{state}")
    assert rc == 0, output
    captured = await tmux.capture_checked(name)
    assert captured.strip(), captured
    assert _extract_live_state(captured, provider)["working"] is (state == "work"), captured


async def _self_close_cli(tmp_path, port, name, seat_token, *flags):
    stream_id = f"{HOST}:{name}"
    services = Path(__file__).resolve().parents[3]
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join(map(str, (services / "agent-orch", services / "_shared"))),
        "AGENT_ORCH_HOST_ID": HOST,
        "AGENT_ORCH_RUNTIME_DIR": str(tmp_path),
        "AGENT_ORCH_MEMORY_REPO": str(tmp_path),
        "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}",
        "AGENT_ORCH_STREAM_ID": stream_id,
        "AGENT_ORCH_STREAM_TOKEN": seat_token,
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", "close", "--operator-confirm", *flags, stream_id,
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(15):
            stdout, stderr = await process.communicate()
    finally:
        if process.returncode is None:
            await terminate_and_reap(process)
    assert stdout, stderr.decode()
    if stdout.decode() == "Close saved. The daemon closes this seat when the current turn ends.\n":
        request_id, = [line.removeprefix("close request ID: ") for line in stderr.decode().splitlines()
                       if line.startswith("close request ID: ")]
        reply = {"type": "close.deferred", "intent_saved": True, "request_id": request_id}
    else:
        reply = json.loads(stdout)
    assert f"close request ID: {reply['request_id']}" in stderr.decode(), stderr.decode()
    return process.returncode, reply


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("flagged", [False, True], ids=["flag-off", "flag-on"])
@pytest.mark.parametrize("flags", [("--defer-if-working",), ()], ids=["explicit-defer", "plain"])
def test_busy_self_close_reconciles_after_idle(tmp_path, provider, flagged, flags):
    async def run():
        async with daemon(tmp_path, with_reconciler=True) as (store, sessions, _, _, _, port, reconciler):
            name = "self-close-seat"
            tmux = sessions.tmux
            token = await _open_self_close_seat(store, sessions, name, provider, flagged)
            before = await store.fetch_session(HOST, name)
            assert before["self_close_on_completion"] is flagged
            await _set_pane_state(tmux, name, provider, "work")
            status, deferred = await _self_close_cli(tmp_path, port, name, token, *flags)
            assert (status, deferred.get("intent_saved")) == (0, True), deferred
            audit = await store.latest_close_audit(f"{HOST}:{name}")
            assert audit["request_id"] == deferred["request_id"] and "working=True" in audit["reason"]
            assert (await store.fetch_session(HOST, name))["status"] == "open"
            assert await tmux.has_session(name)
            print(f"{provider} flag={flagged} busy: {deferred['request_id']} intent saved, exit {status}")

            await _set_pane_state(tmux, name, provider, "idle")
            for pass_number in (1, 2):
                await reconciler.reconcile_once()
                row = await store.fetch_session(HOST, name)
                pane_alive = await tmux.has_session(name)
                print(f"{provider} flag={flagged} idle pass {pass_number}: row={row['status']} pane_alive={pane_alive}")
                if pass_number == 1:
                    first_closed_at = row["closed_at"]

            # When this fails on the pin, prove the same path can close the
            # same idle pane explicitly before asserting the saved-intent result.
            if row["status"] == "open":
                status, control = await _self_close_cli(tmp_path, port, name, token, "--defer-if-working")
                assert (status, control["type"]) == (0, "close.ok"), control
                assert (await store.fetch_session(HOST, name))["status"] == "closed"
                assert not await tmux.has_session(name)
                print(f"{provider} flag={flagged} idle control: {control['request_id']} {control['type']} row=closed pane_alive=False")
            assert (row["status"], pane_alive) == ("closed", False)
            assert row["session_generation"] == before["session_generation"]
            assert row["closed_at"] == first_closed_at and first_closed_at is not None
            closed_requests = await store.submit(lambda conn: [r[0] for r in conn.execute(
                "SELECT request_id FROM v2_close_audit WHERE stream_id=? AND disposition='closed'",
                (f"{HOST}:{name}",),
            )])
            assert closed_requests == [deferred["request_id"]]

    asyncio.run(run())


@pytest.mark.parametrize("missing_generation", [False, True], ids=["replacement", "missing-generation"])
def test_saved_self_close_spares_same_name_successor(tmp_path, missing_generation):
    async def run():
        async with daemon(tmp_path, with_reconciler=True) as (store, sessions, _, _, rpc, port, reconciler):
            name = "self-close-seat"
            token = await _open_self_close_seat(store, sessions, name, "codex", False)
            original = await store.fetch_session(HOST, name)
            await _set_pane_state(sessions.tmux, name, "codex", "work")
            assert (await _self_close_cli(tmp_path, port, name, token))[1]["type"] == "close.deferred"
            # The authenticated direct parent closes a working child with force.
            reply = await rpc({"type": "close", "request_id": "parent-close", "host": HOST,
                               "session_name": name, "operator_confirm": True, "force": True})
            assert reply["type"] == "close.ok", reply
            assert not await sessions.tmux.has_session(name)
            await _open_self_close_seat(store, sessions, name, "codex", False)
            replacement = await store.fetch_session(HOST, name)
            assert replacement["session_generation"] != original["session_generation"]
            if missing_generation:
                def drop_generation(conn):
                    with conn:
                        conn.execute("DELETE FROM v2_session_generations WHERE host=? AND session_name=?", (HOST, name))
                await store.submit(drop_generation)
                assert not (await store.fetch_session(HOST, name)).get("session_generation")
            await _set_pane_state(sessions.tmux, name, "codex", "idle")
            await reconciler.reconcile_once()
            assert (await store.fetch_session(HOST, name))["status"] == "open"
            assert await sessions.tmux.has_session(name)
            assert await store.self_close_intents() == []

    asyncio.run(run())


def test_saved_self_close_retries_after_daemon_restart(tmp_path):
    async def run():
        name = "self-close-seat"
        async with daemon(tmp_path, with_reconciler=True, keep_panes=True) as fixture:
            store, sessions, _, _, _, port, reconciler = fixture
            token = await _open_self_close_seat(store, sessions, name, "claude", False)
            original = await store.fetch_session(HOST, name)
            await _set_pane_state(sessions.tmux, name, "claude", "work")
            _, reply = await _self_close_cli(tmp_path, port, name, token)
            assert reply["type"] == "close.deferred"
            pending, = await store.self_close_intents()
            await reconciler.reconcile_once()
            assert await store.self_close_intents() == [pending]
        async with daemon(tmp_path, with_reconciler=True, restart=True) as fixture:
            restarted, sessions, _, _, _, _, reconciler = fixture
            assert restarted is not store
            assert await restarted.self_close_intents() == [pending]
            await _set_pane_state(sessions.tmux, name, "claude", "idle")
            await reconciler.reconcile_once()
            row = await restarted.fetch_session(HOST, name)
            assert (row["session_generation"], row["status"]) == (original["session_generation"], "closed")
            assert not await sessions.tmux.has_session(name)
            assert await restarted.self_close_intents() == []

    asyncio.run(run())


def test_self_close_child_commands_and_retry_refusal_are_visible(tmp_path):
    async def run():
        async with daemon(tmp_path, with_reconciler=True) as (store, sessions, _, _, rpc, port, reconciler):
            name = "self-close-seat"
            stream_id = f"{HOST}:{name}"
            token = await _open_self_close_seat(store, sessions, name, "codex", False)
            await _set_pane_state(sessions.tmux, name, "codex", "work")
            _, deferred = await _self_close_cli(tmp_path, port, name, token)
            assert deferred["type"] == "close.deferred"
            commands = []
            for child in ("child-a", "child-b"):
                await sessions.tmux.new_session(child, COMMAND)
                row = await sessions.open(HOST, child, parent_stream_id=stream_id)
                commands.append(f"agent-orch reparent {HOST}:{child} --to <open-parent> "
                                f"--expected-generation {row['session_generation']}")
            status, refusal = await _self_close_cli(tmp_path, port, name, token)
            assert (status, refusal["error_code"]) == (1, "close_live_children"), refusal
            assert refusal["error"].count("agent-orch reparent") == len(commands)
            assert all(command in refusal["error"] for command in commands)
            assert all("session_generation" not in item for item in refusal["live_children"])
            await _set_pane_state(sessions.tmux, name, "codex", "idle")
            await reconciler.reconcile_once()
            inspection = await rpc({"type": "inspect_stream", "stream_id": stream_id, "request_id": "inspect-refusal"})
            audit = inspection["close_audit"]
            assert audit["disposition"] == "refused" and audit["request_id"] == deferred["request_id"]
            assert audit["reason"] == f"close_live_children: {refusal['error']}"
            assert await store.self_close_intents() == []
            assert await sessions.tmux.has_session(name)

    asyncio.run(run())


def test_parent_close_refuses_open_child(tmp_path):
    async def run():
        async with daemon(tmp_path) as (store, sessions, ctl, notify, rpc):
            child = await rpc(spawn_payload("child", parent_stream_id=SOURCE, spec_id=SPEC))
            assert child["type"] == "spawn.ok", child
            reply = await rpc({"type": "close", "host": HOST, "session_name": "source",
                               "request_id": "close-source", "operator_confirm": True})
            assert reply.get("error_code") == "close_live_children", reply
            assert (await store.fetch_session(HOST, "source"))["status"] == "open"
            assert await sessions.tmux.has_session("source")
            assert (await store.fetch_session(HOST, "child"))["parent_stream_id"] == SOURCE
    asyncio.run(run())


def test_handoff_reparent_failure_preserves_source(tmp_path, monkeypatch):
    async def run():
        async with daemon(tmp_path) as (store, sessions, ctl, notify, rpc):
            child = await rpc(spawn_payload("child", parent_stream_id=SOURCE, spec_id=SPEC))
            assert child["type"] == "spawn.ok", child
            async def broken(*args):
                raise RuntimeError("injected child transfer failure")
            monkeypatch.setattr(sessions, "reparent_children", broken)
            reply = await rpc(spawn_payload("successor", handoff=True, handoff_from_stream_id=SOURCE))
            assert reply["handoff"]["state"] == "incomplete" and reply["handoff"]["stage"] == "children"
            assert (await store.fetch_session(HOST, "source"))["status"] == "open", reply
            assert await sessions.tmux.has_session("source")
            assert (await store.fetch_session(HOST, "child"))["parent_stream_id"] == SOURCE
    asyncio.run(run())


def test_handoff_preserves_open_producer_prompt(tmp_path):
    async def run():
        async with daemon(tmp_path) as (store, sessions, ctl, notify, rpc):
            ask = _ask("q-continuity", producer=SOURCE)
            ask.pop("_auth_context")
            before = await rpc(ask)
            assert before["type"] == "prompt.ask.ok", before
            original = await notify._db.call("get_agent_question", "q-continuity")
            reply = await rpc(spawn_payload("successor", handoff=True, handoff_from_stream_id=SOURCE))
            assert reply["type"] == "spawn.ok", reply
            assert reply["handoff"]["state"] == "complete"
            question = await notify._db.call("get_agent_question", "q-continuity")
            assert question["state"] == "open", question
            assert question["producer_stream_id"] == HOST + ":successor"
            successor = await store.fetch_session(HOST, "successor")
            assert question["producer_session_generation"] == successor["session_generation"]
            assert question["notification_id"] == original["notification_id"]
            assert question["created_at"] == original["created_at"]
            assert (await store.fetch_session(HOST, "source"))["status"] == "closed"
            card = await notify._db.call("get_notification", question["notification_id"])
            assert card["state"] == "open" and card["answer_to_stream_id"] == HOST + ":successor"
            # A fresh successor connection uses the existing verified relay.
            token = "fixture-successor-token"
            await store.grant_stream_token(HOST, "successor", hashlib.sha256(token.encode()).hexdigest(),
                                           STREAM_TOKEN_HASH_VERSION)
            answered = await rpc({"type": "prompt.answer", "request_id": "successor-answer",
                                  "from_stream_id": HOST + ":successor", "stream_token": token,
                                  "question_id": "q-continuity", "selections": ["yes"]})
            assert answered["type"] == "prompt.answer.ok", answered
            saved = await notify._db.call("get_agent_question", "q-continuity")
            assert saved["state"] == "answered" and saved["answer"]["selections"] == ["yes"]
    asyncio.run(run())
