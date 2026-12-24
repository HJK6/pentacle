"""Cross-store tests. Run explicitly with the publisher checkout (see docs/work-lanes.md)."""
import asyncio
import json
import shlex
import sys
import threading

import pytest

from lane_publication import scan_revision
from test_work_lanes import ASSISTANT, run
from test_work_lane_goals import derive_lane_id, scanner
from test_work_lane_append_socket import append_server
from test_work_lane_completion import lane_now, lifecycle

# These imports intentionally require the companion publisher test environment.
from test_memory_write import candidate, create, repo, save, writer
from test_lane_goals import charter, patch


# Capture the real reader before the publisher's repo fixture substitutes a stub.
read_lane = writer.reader_response
CRASH_AFTER_ACCEPTANCE = """
import json
import os
from pathlib import Path
import sys
import memory_write as writer
import memory_candidate as candidate

writer.REPORT_CLI = sys.argv[2]
advance = candidate.advance_head

def stop(*args, **kwargs):
    advance(*args, **kwargs)
    os._exit(73)

candidate.advance_head = stop
writer.apply(Path(sys.argv[1]), json.loads(sys.argv[3]))
"""


def move_pair(repo, goal):
    return patch(repo, {
        "work/backlog/demo__extra/" + name: {"metadata": {"epic": goal}}
        for name in ("spec.md", "summary.md")
    })


@pytest.mark.parametrize("whole", [False, True], ids=["direct", "whole-goal"])
@pytest.mark.parametrize("mode", ["manual", "routed", "automatic"])
def test_cross_store(repo, monkeypatch, whole, mode):
    token = repo.with_suffix(".token")
    token.write_text("synthetic-reader-secret")
    token.chmod(0o600)
    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN_FILE", str(token))
    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN", token.read_text())
    cli = repo.with_suffix(".cli")
    cli.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' -m agent_orch.cli "$@"\n')
    cli.chmod(0o700)
    monkeypatch.setattr(writer, "reader_response", read_lane)
    monkeypatch.setattr(writer, "REPORT_CLI", str(cli))

    async def body(env):
        source = scanner(repo)
        async with append_server(env, source) as port:
            monkeypatch.setenv("AGENT_ORCH_WS_URL", f"ws://127.0.0.1:{port}")
            monkeypatch.setenv("AGENT_ORCH_HOST_ID", "fixture")
            monkeypatch.setenv("AGENT_ORCH_RUNTIME_DIR", str(repo.with_suffix(".runtime")))

            async def apply(request):
                return await asyncio.to_thread(save, repo, request)

            async def sweep():
                revision = scan_revision(repo)
                assert revision
                scan = source.scan_work_observations()
                assert scan_revision(repo) == revision
                await env.store.reconcile_work_observations(
                    dict(scan, publisher_revision=revision), settle_s=0, sweep=True)

            async def bootstrap(name):
                key = "stream:" + name
                lid = derive_lane_id(ASSISTANT, key)
                response = await asyncio.to_thread(read_lane, ("work", "lane-state"), lid)
                assert response["state"] == "absent"
                await apply(charter(name, lane_id=lid))
                await sweep()
                payload = {
                    "adoption_key": key, "title": name, "icon": "flask", "summary": "Fixture",
                    "owner_kind": "operator", "work_state": "paused",
                    "visible_chat": {"stream_id": ASSISTANT}, "goals": ["epic_" + name],
                }
                await env.op("adopt", payload, request_id="adopt:" + name, inject_goals=False)
                return lid

            src, dst = await bootstrap("origin"), await bootstrap("target")
            await apply(create(epic="epic_origin"))
            await sweep()
            assert env.store.lane_publisher_root == repo

            async def close():
                if mode == "automatic":
                    return await lifecycle(env)
                if mode == "routed":
                    return await env.store.apply_assistant_composite_operation(
                        stream_id=ASSISTANT, operation_id="cancel", operation="lane.decision",
                        actor_stream_id="fixture-root:visible", expected_lane_version=1, lane_id=dst,
                        payload={"transition": "cancel", "decision_id": "cancel",
                                 "from_phase": (await lane_now(env, dst))["phase"],
                                 "to_phase": "cancelled", "operator_basis_message_ids": ["operator"]})
                return await env.op("set_state", {"to": "done", "outcome": "Retained", "reason": "Drained"},
                                    lane=dst, version=1)

            async def refused():
                if mode == "automatic":
                    assert not (await close())["completed"]
                else:
                    with pytest.raises(ValueError, match="publisher_refresh"):
                        await close()

            if mode == "automatic":
                # Certainly empty until the incoming edge wins.
                await apply(patch(repo, {"epics/target.md": {"metadata": {"lane_id": src}}}))
                await sweep()
                assert not (await lane_now(env, dst))["members"]
                request = charter("incoming", lane_id=dst)
            else:
                request = create("incoming", epic="epic_target")
            if whole:
                request = patch(repo, {"epics/origin.md": {"metadata": {"lane_id": dst}}})

            # Force close after the publisher's final read but before the accepted ref advances.
            before = candidate.head(repo)
            start, release = threading.Event(), threading.Event()
            git = candidate.git

            def barrier(root, *args, **kwargs):
                if args[0] == "update-ref":
                    start.set()
                    assert release.wait(15)
                return git(root, *args, **kwargs)

            with monkeypatch.context() as delayed:
                delayed.setattr(candidate, "git", barrier)
                task = asyncio.create_task(apply(request))
                try:
                    while not start.is_set() and not task.done():
                        await asyncio.sleep(0.01)
                    if task.done():
                        await task
                    assert start.is_set() and candidate.head(repo) == before
                    await refused()
                    assert (await lane_now(env, dst))["work_state"] == "paused"
                finally:
                    release.set()
                    result = await task
            await refused()
            await sweep()
            if mode == "automatic":
                assert not (await close())["completed"]
                assert (await lane_now(env, dst))["work_state"] == "paused"
                goal = "origin" if whole else "incoming"
                await apply(patch(repo, {f"epics/{goal}.md": {"metadata": {"lane_id": src}}}))
                await sweep()
                assert dst in (await close())["completed"]
                with pytest.raises(writer.WriteError, match="Closed"):
                    await apply(charter("arrival", lane_id=dst))
                return

            await close()
            done = await lane_now(env, dst)
            assert done["work_state_reason"] == "fd"
            assert done["members"] == ["spec_demo__first" if whole else "spec_demo__incoming"]
            assert (await apply(request))["saved"] == result["saved"]
            assert (await lane_now(env, src))["work_state"] == "paused"
            if mode == "routed":
                with pytest.raises(writer.WriteError, match="Closed"):
                    await apply(charter("late", lane_id=dst))
                return

            # A crash after acceptance must inhibit closure until both recovery and a sweep.
            extra = charter("extra", lane_id=src)
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", CRASH_AFTER_ACCEPTANCE, str(repo), str(cli), json.dumps(extra))
            assert await proc.wait() == 73
            assert scan_revision(repo) is None and not (repo / "epics/extra.md").exists()
            for recovered in (False, True):
                if recovered:
                    await asyncio.to_thread(writer.recover, repo, repo.parent / "drafts")
                    assert scan_revision(repo) and (repo / "epics/extra.md").exists()
                with pytest.raises(ValueError, match="publisher_refresh"):
                    await env.op("set_state", {"to": "done", "reason": "Stale", "outcome": "Retained"},
                                 lane=src, version=1)
            await sweep()
            await apply(create("extra", epic="epic_extra"))
            await sweep()

            async def snapshot():
                return [await env.store.get_work_lane(lid) for lid in (src, dst)]

            # Close won. The entire publisher and both memberships and histories stay put.
            snapshots = await snapshot()
            head = candidate.head(repo)
            for reject in (create("late", epic="epic_target"), charter("late", lane_id=dst),
                           patch(repo, {"epics/extra.md": {"metadata": {"lane_id": dst}}}),
                           move_pair(repo, "epic_target")):
                with pytest.raises(writer.WriteError, match="Closed"):
                    await apply(reject)
                assert candidate.head(repo) == head and await snapshot() == snapshots
                assert candidate.git(repo, "status", "--porcelain") == b""
            await apply(charter("newhome", lane_id=src))
            await apply(move_pair(repo, "epic_newhome"))
            await sweep()
            assert (await lane_now(env, src))["work_state"] == "paused"
            assert (await lane_now(env, dst))["work_state"] == "done"
            assert not (await lifecycle(env))["reopened"]

    run(body)
