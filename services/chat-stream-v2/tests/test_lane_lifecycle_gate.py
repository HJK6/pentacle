"""The lane lifecycle pass asks the feature reader first and takes a writer turn only on yes or unknown."""
import asyncio
import json
import shutil
import sqlite3

import pytest

from store import FeatureReadTimeout, StoreReadBusy
from test_work_lanes import _actual_work_fixture, _lane_activity, _pause_actual, run, seed_legacy_done
from test_work_lane_completion import RecordingSink, build_lane, completed_alerts, reconcile, refresh, scanner, write_item

EMPTY = {"completed": [], "settled": [], "reopened": [], "resumed": []}


def recorded(store):
    """Count the lifecycle writer transactions the store is asked to run."""
    names, submit = [], store.submit

    async def recording(fn, **kwargs):
        names.append(getattr(fn, "__qualname__", ""))
        return await submit(fn, **kwargs)
    store.submit = recording
    return lambda: sum("reconcile_lane_lifecycle" in name for name in names)


async def writer_only(store, error=sqlite3.OperationalError):
    """The same pass with the reader unavailable, so the writer transaction decides."""
    async def unavailable(fn, **kwargs):
        raise error("reader unavailable")
    store.read_feature = unavailable
    try:
        return await store.reconcile_lane_lifecycle()
    finally:
        del store.read_feature


async def rows(store):
    def read(conn):
        lanes = [dict(r) for r in conn.execute(
            "SELECT lane_id,work_state,work_state_reason,version,blocker,parked_at FROM v2_assistant_composite_lanes "
            "ORDER BY lane_id")]
        events = [(r[0], json.loads(r[1])) for r in conn.execute(
            "SELECT event_id,payload_json FROM v2_work_lane_events WHERE actor_stream_id='daemon:reconciler' "
            "ORDER BY event_id")]
        episodes = [r[0] for r in conn.execute("SELECT episode_id FROM v2_work_lane_episodes ORDER BY episode_id")]
        return lanes, events, episodes
    return await store.submit(read)


async def finish(env, root, name, epic):
    shutil.rmtree(root / "work" / "in_progress" / ("demo__" + name))
    write_item(root, name, status="completed", epic=epic)
    await reconcile(env.store, scanner(root))


async def walk(env, root, *, gated):
    """Every lifecycle transition and the quiet state between them, through one store."""
    env.store.lane_presence_reader = lambda: []
    writes, steps = recorded(env.store), []

    async def step():
        before = writes()
        result = await (env.store.reconcile_lane_lifecycle() if gated else writer_only(env.store))
        steps.append((writes() - before, result))
        if gated and writes() == before:
            # A no from the reader: the writer transaction on the same state changes nothing.
            assert await writer_only(env.store) == EMPTY
    opened = await build_lane(env, root, key="stream:open", goal="o", items=[("o1", "in_progress")])
    closed = await build_lane(env, root, key="stream:closed", goal="c", items=[("c1", "completed")])
    held = await build_lane(env, root, key="stream:held", goal="h", items=[("h1", "in_progress")])
    await seed_legacy_done(env, held)
    await step()                                    # closed completes
    await step()                                    # quiet
    await finish(env, root, "o1", "epic_o")
    await step()                                    # opened completes
    await finish(env, root, "h1", "epic_h")
    await step()                                    # manual close retains its reason
    write_item(root, "c2", status="in_progress", epic="epic_c")
    await reconcile(env.store, scanner(root))
    await step()                                    # closed stays closed
    await step()                                    # quiet
    assert {opened["lane_id"], closed["lane_id"], held["lane_id"]} <= {lane["lane_id"] for lane in (await rows(env.store))[0]}
    return steps, await rows(env.store)


def test_gate_no_matches_a_writer_pass_and_transitions_match_the_writer(tmp_path):
    outcomes = {}
    for gated in (True, False):
        (tmp_path / str(gated)).mkdir()

        async def body(env, gated=gated):
            outcomes[gated] = await walk(env, tmp_path / str(gated) / "memory", gated=gated)
        run(body, str(tmp_path / str(gated) / "walk.db"))
    (gated_steps, gated_rows), (writer_steps, writer_rows) = outcomes[True], outcomes[False]
    assert [result for _, result in gated_steps] == [result for _, result in writer_steps]
    assert [result != EMPTY for _, result in gated_steps] == [True, False, True, False, False, False]
    # Exactly one writer transaction for a real transition, none for a quiet pass.
    assert [count for count, _ in gated_steps] == [int(result != EMPTY) for _, result in gated_steps]
    assert gated_rows == writer_rows


@pytest.mark.parametrize("error", [sqlite3.OperationalError, FeatureReadTimeout])
def test_idle_passes_take_no_writer_turn_and_a_reader_error_runs_the_writer(tmp_path, error):
    async def body(env):
        await build_lane(env, tmp_path / "memory", key="stream:idle", goal="i", items=[("i1", "in_progress")])
        env.store.lane_presence_reader = lambda: []
        writes = recorded(env.store)
        for _ in range(5):
            assert await env.store.reconcile_lane_lifecycle() == EMPTY
        await env.store.reconcile_work_lane_episodes(None)  # episodes still run on the writer
        assert writes() == 0
        assert await writer_only(env.store, error) == EMPTY
        assert writes() == 1
    run(body, str(tmp_path / "idle.db"))


def test_capture_age_alone_turns_no_into_yes(tmp_path):
    async def body(env):
        lane, ids = await _actual_work_fixture(env)
        worker, gen = await env.seat("aged-worker", role="worker", assigned_spec_id=ids[0])
        env.store.lane_presence_reader = lambda: [_lane_activity(worker, gen)]
        paused = (await _pause_actual(env, lane))["lane"]
        writes = recorded(env.store)
        age = {"s": 10 ** 6}
        env.store.lane_presence_reader = lambda: [_lane_activity(worker, gen, working=True, age=age["s"])]
        assert await env.store.reconcile_lane_lifecycle() == EMPTY
        assert writes() == 0
        age["s"] = 0  # Only the capture's age moves; no row changes.
        assert (await env.store.reconcile_lane_lifecycle())["resumed"] == [paused["lane_id"]]
        assert writes() == 1
    run(body, str(tmp_path / "aged.db"))


def test_a_lifecycle_yes_is_followed_by_a_fresh_episodes_decision(tmp_path):
    async def body(env):
        root = tmp_path / "memory"
        lane = await build_lane(env, root, key="stream:done", goal="d", items=[("d1", "completed")])
        env.store.lane_presence_reader = lambda: []
        writes, sink = recorded(env.store), RecordingSink()
        await refresh(env, root, sink)
        assert writes() == 1
        # The episodes pass after lifecycle sees the completion it just committed.
        assert completed_alerts(sink, lane["lane_id"]) == 1
    run(body, str(tmp_path / "episodes.db"))


def test_busy_reader_lane_replies_omit_lanes_or_retry_and_force_the_next_frame(monkeypatch):
    import work_lanes_projection
    from main import assemble_server, assemble_sessions
    from sessions import VerbError
    from test_assistant_prose_mirror import ASSISTANT
    from test_work_lanes import FD
    from work_lanes_projection import WorkLanesInventory
    monkeypatch.setattr(work_lanes_projection, "BUSY_RETRY_BACKOFF_S", 0.01)

    async def body(env):
        lane = (await env.adopt(key="stream:busy", state="paused", lead=False, owner="operator"))["lane"]
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.assistant_composite = env.composite
        frames, sent = [], asyncio.Event()

        async def broadcast(frame):
            frames.append(frame)
            sent.set()
        server.work_lanes = WorkLanesInventory(env.store, sessions, broadcast, refresh_min_s=0)
        assert await server.work_lanes.emit_if_changed()
        sent.clear()

        async def busy(fn):
            raise StoreReadBusy("store reader queue is full")
        env.store.read = busy
        operator = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        msg = {"subscribe": {"snapshot": True}, "capabilities": {"work_lanes_v1": True}, "_auth_context": operator}
        frames_out = await server._on_hello(msg)
        assert frames_out[0]["type"] == "hello" and "work_lanes" not in frames_out[1]
        reply = await server._on_list_sessions(msg)
        assert reply["type"] == "list_sessions.ok" and "work_lanes" not in reply
        set_members = {"operation": "work_lane.set_members", "lane_id": lane["lane_id"], "composite_stream_id": ASSISTANT,
                       "_auth_context": {"token_verified": True, "stream_id": FD, "session_generation": env.gen}}
        for verb, request in ((server._on_work_lanes_list, {"_auth_context": operator}),
                              (server._on_assistant_operation, set_members)):
            with pytest.raises(VerbError) as exc:
                await verb(request)
            assert exc.value.code == "work_lanes_busy"
            assert exc.value.extra == {"retryable": True, "action_committed": False}
        del env.store.read
        await asyncio.wait_for(sent.wait(), 10)
        # The lanes did not change, yet the next frame is sent to fill the replies that left them out.
        assert len(frames) == 2 and frames[1]["lanes"] == frames[0]["lanes"]
    run(body)
