"""QA reject limits do not freeze actual handoffs or non-QA spawns."""

import asyncio
import hashlib

import pytest

import launch
from spawnctl import SpawnCtl
from test_spec_binding_provenance import SpawnTmux
from test_window_schedule_contract import RouteProbeSpecs
from test_qa_dispatch_counter import LEAD, SPEC, TOKEN, state, two_rejects, issue


@pytest.mark.parametrize(
    "kind", ["worker", "handoff", "scheduled_handoff", "scheduled_missing_generation"]
)
def test_real_spawn_exemptions(monkeypatch, tmp_path, kind):

    async def run():
        store, sessions, _, comms, ledger, server = await state()
        import thread_registry
        await store.submit(thread_registry.initialize)

        class Tmux(SpawnTmux):
            async def stage_text(self, path, data):
                pass

            async def capture(self, name):
                return "❯\n⏵⏵ bypass permissions"

        tmux = Tmux()
        machine = launch.local_machine(
            "localhost",
            cwd=str(tmp_path),
            claude_bin="/test/claude",
            projects_root=str(tmp_path),
            agent_orch_bin_dir="/test/bin",
        )
        ctl = SpawnCtl(
            store, sessions, tmux=tmux, machine=machine, specs=RouteProbeSpecs()
        )
        try:
            await two_rejects(comms, ledger, server)
            sessions.tmux = tmux
            msg = {
                "objective": "Continue owned work",
                "session_name": "exempt-" + kind,
                "request_id": "exempt-" + kind,
                "spec_id": SPEC,
                "provider": "claude",
                "model": "claude-opus-4-8",
                "effort": "high",
            }
            if kind == "worker":
                msg.update(role="worker", parent_stream_id=LEAD, stream_token=TOKEN)
            else:
                token = "handoff-source-token"
                source = await sessions.open(
                    "localhost",
                    "source",
                    role="qa",
                    provider="claude",
                    effective_model="claude-opus-4-8",
                    effective_effort="high",
                    spec_id=SPEC,
                    spec_ids=[SPEC],
                    spec_binding_provenance=[
                        {
                            "spec_id": SPEC,
                            "provenance": "spawn_explicit",
                            "granting_principal": "operator",
                            "granted_at": "2026-09-12T00:00:00Z",
                        }
                    ],
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    token_hash_version="sha256:v1",
                )
                tmux.live.add("source")
                msg.update(
                    handoff=True,
                    handoff_from_stream_id="localhost:source",
                    stream_token=token,
                    caller_stream_id="localhost:source",
                    from_stream_id="localhost:source",
                )
            if kind in ("scheduled_handoff", "scheduled_missing_generation"):
                from window_schedule import WindowSchedule
                from datetime import datetime, timedelta, timezone
                import uuid

                schedule = WindowSchedule(
                    store, sessions, comms, ctl, local_host="localhost"
                )
                schedule.mark_store_ready()
                scheduled = {
                    **msg,
                    "type": "schedule.insert",
                    "request_id": str(uuid.uuid4()),
                    "target_host": "localhost",
                    "spec_ids": [SPEC],
                    "fires_at_utc": (
                        datetime.now(timezone.utc) + timedelta(minutes=10)
                    ).isoformat(),
                }
                auth = await server._auth_context(object(), scheduled)
                assert auth["token_verified"] and auth["stream_id"] == "localhost:source"
                assert auth["session_generation"] == source["session_generation"]
                if kind == "scheduled_missing_generation":
                    # Simulate a schedule recorded without its owner's generation.
                    auth.pop("session_generation")
                scheduled["_auth_context"] = auth
                inserted = await schedule.schedule_insert(scheduled)
                result = await schedule._fire_schedule(
                    inserted["schedule"]["schedule_id"]
                )
                assert result["schedule"]["state"] == "fired"
                (successor,) = tmux.live - {"source"}
                outcome = await store.get_spawn_outcome("localhost", successor)
                receipt = outcome["delivery_receipt"]["handoff"]
                current = await store.fetch_session("localhost", "source")
                assert current["session_generation"] == source["session_generation"]
                assert receipt["source_generation"] == source["session_generation"]
                if kind == "scheduled_missing_generation":
                    assert receipt["authorization"]["scheduled_generation"] is None
                    assert receipt["state"] == "incomplete"
                    assert receipt["recovery"] == "manual"
                    assert receipt["error_code"] == "stale_owner_generation"
                    assert current["status"] == "open" and current["close_kind"] is None
                    assert tmux.live == {"source", successor}
                else:
                    assert receipt["authorization"]["scheduled_generation"] == source["session_generation"]
                    assert receipt["state"] == "complete"
                    assert current["status"] == "closed" and current["close_kind"] == "handed_off"
                    assert tmux.live == {successor}
            else:
                if kind == "handoff":
                    auth = await server._auth_context(object(), msg)
                    assert auth["token_verified"] and auth["stream_id"] == "localhost:source"
                    assert auth["session_generation"] == source["session_generation"]
                    msg["_auth_context"] = auth
                result = await ctl.spawn(msg, "localhost")
                assert result["type"] == "spawn.ok"
                assert "exempt-" + kind in tmux.live
                if kind == "handoff":
                    receipt = result["handoff"]
                    assert receipt["kind"] == "self" and receipt["state"] == "complete"
                    assert receipt["authorization"]["actor"] == "localhost:source"
                    assert receipt["authorization"]["generation"] == source["session_generation"]
                    current = await store.fetch_session("localhost", "source")
                    assert current["status"] == "closed" and current["close_kind"] == "handed_off"
            assert len((await issue(server, "show"))["commissions"]) == 2
        finally:
            await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
            for name in tuple(tmux.live):
                await tmux.kill_session(name)
            store.stop()

    asyncio.run(run())
