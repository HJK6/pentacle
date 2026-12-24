"""Real CLI -> loopback daemon -> disposable file Store, with no running lead."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

from server import Server
from main import assemble_server
from sessions import Sessions
from main import assemble_sessions
from store import STREAM_TOKEN_HASH_VERSION
from test_work_lanes import FD, run, synthetic_epic
from test_work_lane_goals import write_goal
from test_assistant_prose_mirror import ASSISTANT
from work_lanes_projection import WorkLanesInventory
from _shared.specs_service import SpecsSubsystem
from _shared.work_goals import derive_lane_id


async def cli_call(port, tmp_path, *args, expected_status=0, command="work-lane", stream_id=FD):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
           "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "agent-orch"),
           "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}", "AGENT_ORCH_TOKEN": "",
           "AGENT_ORCH_HOST_ID": stream_id.split(":", 1)[0], "AGENT_ORCH_STREAM_ID": stream_id,
           "AGENT_ORCH_STREAM_TOKEN": "fixture-lane-token",
           "AGENT_ORCH_RUNTIME_DIR": str(tmp_path / "cli"), "AGENT_ORCH_MEMORY_REPO": str(tmp_path / "memory"),
           "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": ASSISTANT}
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli", command, *args,
                                                env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 15)
    except BaseException:
        proc.kill()
        await proc.wait()
        raise
    assert proc.returncode == expected_status, (proc.returncode, stdout.decode(), stderr.decode())
    return json.loads(stdout)


def test_leadless_progress_changes_within_one_automatic_sweep(tmp_path, monkeypatch):
    memory = tmp_path / "memory"
    folder = memory / "work" / "in_progress" / "demo__bridge"
    folder.mkdir(parents=True)
    spec = folder / "spec.md"
    content = "---\nid: spec_demo__bridge\ntitle: Paper bridge\n---\n## Estimate\n- elapsed_delivery_h: 3–5 (median 4)\n- remaining_work_h: 3–5 (median 4) as_of 2026-10-09 provisional\n- basis: none (provisional)\n## Acceptance Criteria\n- [ ] Assemble.\n"
    spec.write_text(content)
    (folder / "summary.md").write_text("**Next action** — Inspect the span.\n")
    for status, identity in (("completed", "spec_demo__finished"), ("deprecated", "spec_demo__retired")):
        other = memory / "work" / status / identity
        other.mkdir(parents=True)
        (other / "spec.md").write_text(content.replace("spec_demo__bridge", identity).replace("[ ]", "[x]"))
        (other / "summary.md").write_text("**Status** — Retained outcome.\n")
    # The lane env.adopt creates (default key "stream:x") needs its goal observed on
    # disk, or the real sweep leaves the goal uncertain and completion_pending reads
    # null; an empty goal keeps the lane open (completion_pending False), as expected.
    write_goal(memory, derive_lane_id(ASSISTANT, "stream:x"),
               name=synthetic_epic("stream:x").removeprefix("epic_"))
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(memory))

    async def body(env):
        token_hash = hashlib.sha256(b"fixture-lane-token").hexdigest()
        assert await env.store.grant_stream_token("fixture-root", "visible", token_hash, STREAM_TOKEN_HASH_VERSION) == "ok"
        lane = (await env.adopt(state="paused", lead=False, owner="operator"))["lane"]
        sessions = assemble_sessions(env.store, tmux=None, local_host="fixture-root")
        await sessions.refresh()
        server = assemble_server(port=0, store=env.store, sessions=sessions, local_host="fixture-root")
        server.assistant_composite = env.composite
        specs = SpecsSubsystem(session_summaries=sessions.list_open, changed_callback=lambda ids: None, debounce_s=0)
        inv = WorkLanesInventory(env.store, sessions, server.broadcast, specs=specs, sweep_interval_s=0.2, settle_s=0)
        server.work_lanes = inv
        try:
            port = await server.bind()
            bound = await cli_call(port, tmp_path, "set-members", lane["lane_id"], "--member", "spec_demo__bridge",
                                   "--member", "spec_demo__finished", "--member", "spec_demo__retired",
                                   "--expected-version", str(lane["version"]), "--request-id", "socket-members",
                                   "--composite-stream-id", ASSISTANT)
            assert bound["lane"]["work_state"] == "paused"
            inv.start()
            await inv._task
            first = await cli_call(port, tmp_path, "show", lane["lane_id"], "--members", "--json")
            assert first["members"][0]["estimate"]["as_of"] == "2026-10-09"
            assert first["members"][0]["estimate"]["provisional"] is True
            assert first["members"][0]["estimate_exempt"] is False
            assert first["members"][0]["ac_checked"] == 0
            assert [m["status"] for m in first["members"]] == ["in_progress", "completed", "deprecated"]
            assert (first["projection"]["items_open"], first["projection"]["items_completed"],
                    first["projection"]["items_dropped"]) == (1, 1, 1)
            assert first["projection"]["open_estimate_h"] == {"p25": 3, "p75": 5, "median": 4}
            assert first["projection"]["completion_pending"] is False
            assert first["projection"]["lead_reported_done"] is None
            assert first["projection"]["stale"] is False
            listed = await cli_call(port, tmp_path, "list", "--json")
            for key in ("completion_pending", "lead_reported_done", "stale"):
                assert listed["lanes"][0][key] is first["projection"][key]
            version = first["lane"]["version"]
            prior_sweep = inv._last_sweep
            spec.write_text(content.replace("[ ]", "[x]"))
            # Wait for exactly the first automatic sweep after the write, then read once.
            # No explicit refresh or agent action can make this observation converge.
            async with asyncio.timeout(3):
                while inv._last_sweep == prior_sweep:
                    await asyncio.sleep(0.01)
            shown = await cli_call(port, tmp_path, "show", lane["lane_id"], "--members", "--json")
            assert shown["members"][0]["ac_checked"] == 1
            assert shown["projection"]["state"] == "paused" and shown["projection"]["lead"] is None
            assert shown["lane"]["version"] == version
            assert shown["members"][0]["next_action_text"] == "Inspect the span."
            assert len([e for e in shown["events"] if e["operation"] == "item_change"]) == 1
            assert shown["updates"] == []
        finally:
            await inv.stop()
            await server.close()
            assert server._ws_server is None
    run(body, str(tmp_path / "fixture.db"))


def test_real_cli_conflict_has_exact_code_and_lane_id(tmp_path):
    from test_work_lane_progress import A, a1_holder, a1_snapshot
    async def body(env):
        token_hash = hashlib.sha256(b"fixture-lane-token").hexdigest()
        assert await env.store.grant_stream_token("fixture-root", "visible", token_hash, STREAM_TOKEN_HASH_VERSION) == "ok"
        holder = await a1_holder(env)
        target = (await env.adopt("stream:socket-target", state="paused", owner="operator"))["lane"]
        sessions = assemble_sessions(env.store, tmux=None, local_host="fixture-root")
        await sessions.refresh()
        server = assemble_server(port=0, store=env.store, sessions=sessions, local_host="fixture-root")
        server.assistant_composite = env.composite
        try:
            port = await server.bind()
            before = await env.store.get_work_lane(target["lane_id"])
            reply = await cli_call(port, tmp_path, "set-members", target["lane_id"], "--member", A,
                "--expected-version", "0", "--request-id", "socket-conflict", "--composite-stream-id", ASSISTANT,
                expected_status=1)
            assert reply["error_code"] == "work_lane_member_conflict" and holder["lane_id"] in reply["error"]
            assert await env.store.get_work_lane(target["lane_id"]) == before
            reply = await cli_call(port, tmp_path, "set-members", target["lane_id"], "--member", "spec_demo__new",
                "--expected-version", "0", "--request-id", "socket-stale", "--composite-stream-id", ASSISTANT,
                expected_status=1)
            assert reply["error_code"] == reply["error"] == "assistant_lane_version_conflict"
        finally:
            await server.close()
            assert server._ws_server is None
    run(body, str(tmp_path / "fixture.db"))


def test_real_cli_preview_then_apply_both_shapes(tmp_path):
    """V8: the real CLI `adopt --preview` -> FD edit -> `adopt --apply` roundtrip both
    creates a new-lane adoption (by adoption_key) and promotes a routing row (by
    lane_id), each only once its goal charter is observed. No mock is in the path."""
    from test_work_lane_goals import write_goal, reconcile, scanner
    from test_work_lanes_adoption import _admit_routing_lane
    memory = tmp_path / "memory"
    (memory / "work").mkdir(parents=True)

    async def body(env):
        token_hash = hashlib.sha256(b"fixture-lane-token").hexdigest()
        assert await env.store.grant_stream_token("fixture-root", "visible", token_hash, STREAM_TOKEN_HASH_VERSION) == "ok"
        # New-lane candidate: an adoptable visible lead seat. Promotion candidate: an
        # admitted routing row. Each needs its goal charter observed before adopt.
        sid, _gen = await env.seat("preview-lead", role="lead", parent_stream_id=FD)
        new_lane = derive_lane_id(ASSISTANT, "stream:" + sid)
        promote_lane = "wl-previewpromote000000000"
        await _admit_routing_lane(env, promote_lane, "Routing candidate", "preview-request")
        write_goal(memory, new_lane, "newlane")
        write_goal(memory, promote_lane, "promote")
        await reconcile(env.store, scanner(memory))
        sessions = assemble_sessions(env.store, tmux=None, local_host="fixture-root")
        await sessions.refresh()
        server = assemble_server(port=0, store=env.store, sessions=sessions, local_host="fixture-root")
        server.assistant_composite = env.composite
        specs = SpecsSubsystem(session_summaries=sessions.list_open, changed_callback=lambda ids: None, debounce_s=0)
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast, specs=specs,
                                               sweep_interval_s=0.2, settle_s=0)
        try:
            port = await server.bind()
            preview = await cli_call(port, tmp_path, "adopt", "--preview", "--composite-stream-id", ASSISTANT)
            cands = {c.get("lane_id") or c["adoption_key"]: c for c in preview["candidates"]}
            assert ("stream:" + sid) in cands and promote_lane in cands
            newc, promc = cands["stream:" + sid], cands[promote_lane]
            # A new-lane candidate is display-only on new_lane_id and carries no lane_id.
            assert newc["new_lane_id"] == new_lane and not newc.get("lane_id")

            async def apply_one(entry, goals, *, status=0):
                plan = tmp_path / "plan.json"
                plan.write_text(json.dumps([{**entry, "owner_kind": "operator", "icon": "cube",
                                             "work_state": "paused", "goals": goals}]))
                return await cli_call(port, tmp_path, "adopt", "--apply", str(plan),
                                      "--composite-stream-id", ASSISTANT, expected_status=status)

            # The FD edits the preview (owner_kind + the observed goal) and applies each shape.
            out_new = await apply_one(newc, ["epic_newlane"])
            out_prom = await apply_one(promc, ["epic_promote"])
            assert str(out_new["response"]["type"]).endswith(".ok"), out_new
            assert str(out_prom["response"]["type"]).endswith(".ok"), out_prom
            n = (await env.store.get_work_lane(new_lane))["lane"]
            p = (await env.store.get_work_lane(promote_lane))["lane"]
            assert n["lane_id"] == new_lane and n["work_state"] == "paused"
            assert p["lane_id"] == promote_lane and p["work_state"] == "paused"
        finally:
            await server.close()
            assert server._ws_server is None
    run(body, str(tmp_path / "fixture.db"))
