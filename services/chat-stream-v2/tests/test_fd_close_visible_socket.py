"""FD close through the public CLI, scratch daemon and owned real panes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from server import Server
from main import assemble_server
from sessions import Sessions
from main import assemble_sessions
from store import Store, STREAM_TOKEN_HASH_VERSION
from tmux_transport import Tmux
from _shared.work_goals import derive_lane_id
from test_work_lanes import seed_pending_goal

HOST = "fixture-fd"
FD = HOST + ":front-desk"
REASON = "Operator fixture-directive: close absorbed disposable kickoff; custody with FD"


@pytest.mark.parametrize("protected", [None, "lead", "chat"], ids=["close", "operator-lead", "operator-chat"])
def test_fd_closes_visible_seat_without_lifecycle_grant(tmp_path, isolated_tmux_env, protected):
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        tmux = Tmux()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        server = assemble_server(host="127.0.0.1", port=0, store=store, sessions=sessions, local_host=HOST)
        composite = None
        try:
            for name in ("front-desk", "target"):
                await tmux.new_session(name, "echo ready; exec sleep 600")
                assignment = "spec_demo__managed" if name == "target" and protected != "chat" else None
                await sessions.open(HOST, name, provider="codex", pane_status="pane_alive", bootstrap_state="ready",
                                    assigned_spec_id=assignment)
            fd = await store.fetch_session(HOST, "front-desk")
            target = await store.fetch_session(HOST, "target")
            composite = AssistantComposite(store, config=AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": HOST + ":assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": FD,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": fd["session_generation"],
            }))
            server.assistant_composite = composite
            sessions.assistant.front_desk = composite
            token = "synthetic-fd-token"
            await store.grant_stream_token(HOST, "front-desk", hashlib.sha256(token.encode()).hexdigest(),
                                           STREAM_TOKEN_HASH_VERSION)
            grant = await store.lifecycle_authority_current()
            assert grant["stream_id"] is None
            port = await server.bind()
            saved_lane = None
            if protected:
                await composite.ensure_projection()
                # A lane cannot be created without an observed goal charter naming it.
                await seed_pending_goal(store, "epic_fdclose", derive_lane_id(HOST + ":assistant", "stream:target"))
                payload = {"adoption_key": "stream:target", "title": "Disposable operator lane", "icon": "cube",
                    "summary": "Synthetic protected close fixture", "owner_kind": "operator",
                    "work_state": "paused", "no_spec_reason": "Isolated acceptance", "goals": ["epic_fdclose"],
                    "visible_chat": {"stream_id": HOST + ":target", "generation": target["session_generation"]}}
                if protected == "lead":
                    await sessions.set_role(HOST, "target", "lead", auth_context={"operator_authenticated": True})
                    payload["lead"] = {"stream_id": HOST + ":target", "generation": target["session_generation"]}
                    payload["visible_chat"] = {"stream_id": HOST + ":assistant"}
                adopted = await composite.operation({"type": "assistant.operation", "request_id": "adopt-target",
                    "composite_stream_id": HOST + ":assistant", "dispatch_id": "none", "operation": "work_lane.adopt",
                    "payload": payload, "_auth_context": {"token_verified": True, "stream_id": FD,
                        "session_generation": fd["session_generation"]}}, actor_stream_id=FD)
                saved_lane = adopted["lane"]
            env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8",
                   "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "agent-orch"),
                   "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}", "AGENT_ORCH_TOKEN": "",
                   "AGENT_ORCH_HOST_ID": HOST, "AGENT_ORCH_STREAM_ID": FD,
                   "AGENT_ORCH_STREAM_TOKEN": token, "AGENT_ORCH_RUNTIME_DIR": str(tmp_path / "cli"),
                   "AGENT_ORCH_MEMORY_REPO": str(tmp_path / "memory")}
            async def close():
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "agent_orch.cli", "close", HOST + ":target", "--reason", REASON,
                    "--expected-generation", target["session_generation"], env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), 20)
                except BaseException:
                    proc.kill()
                    await proc.wait()
                    raise
                assert stdout, stderr.decode()
                return proc.returncode, json.loads(stdout)
            code, reply = await close()
            row = await store.fetch_session(HOST, "target")
            alive = await tmux.has_session("target")
            # Keep refusal/death observations in RED output as well as GREEN.
            assert code == 0, {"reply": reply, "target_status": row["status"], "pane_alive": alive}
            assert reply["type"] == "close.ok" and row["status"] == "closed" and not alive
            rows = [r for r in await store.lifecycle_authority_audit_rows(limit=20)
                    if r["action"].startswith("manager_close")]
            assert {(r["action"], r["result"]) for r in rows} == {
                ("manager_close", "admitted"), ("manager_close", "applied")}
            assert all(r["actor_kind"] == "front_desk" and r["actor_identity"] == FD
                       and r["actor_generation"] == fd["session_generation"]
                       and r["target_generation"] == target["session_generation"]
                       and r["reason"] == REASON and r["request_id"] for r in rows)
            audit = await store.latest_close_audit(HOST + ":target")
            assert audit["actor_kind"] == "front_desk" and audit["closed_by"] == FD
            if protected:
                assert (await store.get_work_lane(saved_lane["lane_id"]))["lane"] == saved_lane
            assert await store.lifecycle_authority_current() == grant
            code, repeat = await close()
            assert code == 0 and repeat["type"] == "close.already_closed", repeat
        finally:
            await server.close()
            if composite is not None:
                await composite.stop()
            await tmux.run("kill-server")
            rc, _ = await tmux.run("list-sessions")
            assert rc != 0, "owned tmux socket survived cleanup"
            store.stop()
    asyncio.run(run())


def test_rebind_then_fd_close_stale_tell_and_held_digest_follow_binding(tmp_path, isolated_tmux_env, monkeypatch):
    """Real WebSocket + CLI: rebind A -> B, B closes a non-child, a tell to A
    and a hold made for A both fold into one digest for B."""
    from comms import Comms
    from spawnctl import SpawnCtl
    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_S", "0")
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        tmux = Tmux()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        comms = Comms(store, sessions, SpawnCtl(store, sessions, tmux=tmux), attachment_root=tmp_path / "attachments")
        server = assemble_server(host="127.0.0.1", port=0, store=store, sessions=sessions, comms=comms, local_host=HOST)
        composite = None
        try:
            for name in ("front-desk", "desk-b", "worker", "target"):
                await tmux.new_session(name, "echo ready; exec sleep 600")
                await sessions.open(HOST, name, provider="codex", pane_status="pane_alive", bootstrap_state="ready",
                                    effective_model="fixture-model", effective_effort="medium", role="lead")
            rows = {n: await store.fetch_session(HOST, n) for n in ("front-desk", "desk-b", "worker", "target")}
            composite = AssistantComposite(store, config=AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": HOST + ":assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": FD,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": rows["front-desk"]["session_generation"],
            }))
            await composite.load_binding()
            server.assistant_composite = composite
            server.assistant_composites = {composite.env_config.name: composite}
            sessions.assistant.front_desk = composite
            comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            comms.front_desk_digest = composite.front_desk_digest
            tokens = {}
            for name in ("front-desk", "desk-b", "worker"):
                tokens[name] = f"synthetic-{name}-token"
                await store.grant_stream_token(HOST, name, hashlib.sha256(tokens[name].encode()).hexdigest(),
                                               STREAM_TOKEN_HASH_VERSION)
            port = await server.bind()
            async def cli(seat, *argv):
                env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8",
                       "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "agent-orch"),
                       "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}", "AGENT_ORCH_TOKEN": "",
                       "AGENT_ORCH_HOST_ID": HOST, "AGENT_ORCH_STREAM_ID": f"{HOST}:{seat}",
                       "AGENT_ORCH_STREAM_TOKEN": tokens[seat], "AGENT_ORCH_RUNTIME_DIR": str(tmp_path / ("cli-" + seat)),
                       "AGENT_ORCH_MEMORY_REPO": str(tmp_path / "memory")}
                proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli", *argv, env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), 20)
                except BaseException:
                    proc.kill()
                    await proc.wait()
                    raise
                assert stdout, stderr.decode()
                return proc.returncode, json.loads(stdout.decode().strip().splitlines()[-1])
            code, held = await cli("worker", "tell", FD, "Routine synthetic message before swap")
            assert code == 0 and held["delivery_status"] == "persisted", held
            from test_assistant_hot_rebind import record_handoff_proof
            await record_handoff_proof(store, HOST + ":desk-b", FD)
            code, rebound = await cli("desk-b", "assistant", "rebind", "--target", HOST + ":desk-b",
                                      "--request-id", "socket-a-to-b", "--expected-revision", "0")
            assert code == 0 and rebound["type"] == "assistant.rebind.ok", rebound
            await store.update_session(HOST, "target", assigned_spec_id="spec_demo__managed")
            code, closed = await cli("desk-b", "close", HOST + ":target", "--reason", REASON,
                                     "--expected-generation", rows["target"]["session_generation"])
            assert code == 0 and closed["type"] == "close.ok", closed
            assert not await tmux.has_session("target")
            code, stale = await cli("worker", "tell", FD, "Routine synthetic message after swap")
            assert code == 0 and stale["delivery_status"] == "persisted", stale
            await composite.front_desk_digest.tick()
            digests = await store.submit(lambda c: [dict(r) for r in c.execute(
                "SELECT recipient_stream_id, body FROM v2_outbound_notices WHERE kind='lane_digest'")])
            assert [d["recipient_stream_id"] for d in digests] == [HOST + ":desk-b"]
            assert "before swap" in digests[0]["body"] and "after swap" in digests[0]["body"]
            effective = await store.lifecycle_authority_effective()
            assert effective["holder_stream_id"] == HOST + ":desk-b"
            assert (await store.lifecycle_authority_current())["stream_id"] is None
        finally:
            await server.close()
            if composite is not None:
                await composite.stop()
            await tmux.run("kill-server")
            rc, _ = await tmux.run("list-sessions")
            assert rc != 0, "owned tmux socket survived cleanup"
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("confirm", [False, True], ids=["without-confirm", "with-confirm"])
def test_fd_closes_unmanaged_seat_over_lead_refusals(tmp_path, isolated_tmux_env, confirm):
    """Exercise the CLI/socket/daemon path with a rootless disposable seat."""
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        tmux = Tmux()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        server = assemble_server(host="127.0.0.1", port=0, store=store, sessions=sessions, local_host=HOST)
        composite = None
        try:
            for name in ("front-desk", "lead", "target"):
                await tmux.new_session(name, "echo ready; exec sleep 600")
                await sessions.open(HOST, name, provider="codex", pane_status="pane_alive", bootstrap_state="ready",
                                    role="lead" if name == "lead" else None)
            fd = await store.fetch_session(HOST, "front-desk")
            # Recreate the legacy unmanaged row shape: new opens use an empty
            # commissioner sentinel, while older operator-started rows may be NULL.
            await store.submit(lambda conn: (conn.execute(
                "UPDATE sessions SET commissioner_stream_id=NULL WHERE host=? AND session_name=?",
                (HOST, "target")), conn.commit()))
            target = await store.fetch_session(HOST, "target")
            assert target["parent_stream_id"] is None and target["commissioner_stream_id"] is None
            composite = AssistantComposite(store, config=AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": HOST + ":assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": FD,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": fd["session_generation"],
            }))
            server.assistant_composite = composite
            sessions.assistant.front_desk = composite
            for name in ("front-desk", "lead"):
                token = "synthetic-" + name
                await store.grant_stream_token(HOST, name, hashlib.sha256(token.encode()).hexdigest(),
                                               STREAM_TOKEN_HASH_VERSION)
            port = await server.bind()
            async def cli(name, *args):
                env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8",
                       "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "agent-orch"),
                       "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}", "AGENT_ORCH_TOKEN": "",
                       "AGENT_ORCH_HOST_ID": HOST, "AGENT_ORCH_STREAM_ID": HOST + ":" + name,
                       "AGENT_ORCH_STREAM_TOKEN": "synthetic-" + name,
                       "AGENT_ORCH_RUNTIME_DIR": str(tmp_path / ("cli-" + name)),
                       "AGENT_ORCH_MEMORY_REPO": str(tmp_path / "memory")}
                proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli", *args,
                    env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), 20)
                except BaseException:
                    proc.kill()
                    await proc.wait()
                    raise
                assert stdout, stderr.decode()
                return proc.returncode, json.loads(stdout.decode().strip().splitlines()[-1])
            common = ("--reason", REASON, "--expected-generation", target["session_generation"])
            rc, reparent = await cli("lead", "reparent", HOST + ":target", "--to", HOST + ":lead", *common)
            assert rc == 1 and reparent["error_code"] == "reparent_unauthorized", reparent
            rc, lead_close = await cli("lead", "close", HOST + ":target", *common)
            assert rc == 1 and lead_close["error_code"] == "close_unauthorized", lead_close
            args = ("--operator-confirm",) if confirm else ()
            rc, desk_close = await cli("front-desk", "close", HOST + ":target", *common, *args)
            print({"reparent": reparent, "lead_close": lead_close, "desk_close": desk_close})
            assert rc == 0 and desk_close["type"] == "close.ok", desk_close
            assert not await tmux.has_session("target")
            audit = await store.latest_close_audit(HOST + ":target")
            assert audit["actor_kind"] == "front_desk" and audit["closed_by"] == FD
            rows = await store.lifecycle_authority_audit_rows(limit=20)
            assert any(r["action"] == "manager_close" and r["result"] == "applied"
                       and r["actor_identity"] == FD and r["reason"] == REASON for r in rows)
        finally:
            await server.close()
            if composite is not None:
                await composite.stop()
            await tmux.run("kill-server")
            store.stop()
    asyncio.run(run())
