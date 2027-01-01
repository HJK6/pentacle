"""The lane list names where each item with an open question is, so that no page has to look for it."""
import asyncio
from contextlib import asynccontextmanager
import json
import threading

import pytest

from _shared.work_goals import goal_id
from notify import Notify
from session_names import DIRECT_SESSION_PREFIX
from test_operator_wait_snooze import FUTURE, LEAD, OTHER, SPEC, ask, questions, snooze
from test_question_contract_d3 import _FakeSessions
from test_work_lane_goals import adopt_with_goal, reconcile, scanner, write_goal, write_item
from test_work_lane_updates import connect, daemon, rpc
from test_work_lanes import run
from work_lanes_projection import LANE_FRAME_CAP, build_frame, frame_for_reader

ASKED = {"count": 1, "first_question_id": "q-one", "operator": True, "shared": True}
LATER = {**ASKED, "count": 0, "first_question_id": None}


def lane(index, *specs, **fields):
    return {"lane_id": f"wl-{index:03}", "title": f"Lane {index}", "work_state": "paused", "work_state_reason": "fd",
            "owner_kind": "fd", "version": 1, "updated_at": f"2026-11-02T00:{index // 60:02}:{index % 60:02}Z",
            "_members": [{"spec_id": spec, "status": "in_progress", "title": "Item"} for spec in specs], **fields}


def places(rows, questions, *, operator=True):
    return frame_for_reader(build_frame(rows, {}, questions_by_spec=questions), operator=operator).get("question_places")


def test_goal_and_item_outside_every_preview(tmp_path):
    async def body(env):
        row = await adopt_with_goal(env)
        for i in range(12):
            write_goal(tmp_path, row["lane_id"], name="fixture" if not i else f"g{i:02}", rank=i, title=f"Goal {i}")
            write_item(tmp_path, f"n{i:02}", epic="epic_fixture" if not i else f"epic_g{i:02}")
        source = scanner(tmp_path)
        await reconcile(env.store, source)
        asked = {f"spec_demo__n{i:02}": LATER for i in range(12)} | {"spec_demo__nowhere": ASKED}
        rows = await env.store.work_lane_rows()
        frame = build_frame(rows, {}, questions_by_spec=asked)
        shown, = frame["lanes"]
        assert len(shown["members"]) < 12 and len(shown["goals"]) < 12
        assert frame["question_places"] == {f"spec_demo__n{i:02}": {
            "lane_id": row["lane_id"], "goal_id": goal_id("epic_fixture" if not i else f"epic_g{i:02}"),
            "goal_title": f"Goal {i}", "title": f"Item n{i:02}"} for i in range(12)}
        # The item moves to another goal: the same field names the new one.
        write_item(tmp_path, "n11", epic="epic_g01")
        await reconcile(env.store, source)
        frame = build_frame(await env.store.work_lane_rows(), {}, questions_by_spec=asked)
        assert frame["question_places"]["spec_demo__n11"]["goal_title"] == "Goal 1"
    run(body)


def test_first_shown_lane_wins_and_lanes_outside_the_list_are_not_named():
    rows = [lane(i, "spec_demo__both", f"spec_demo__own{i}") for i in range(LANE_FRAME_CAP + 1)]
    asked = {"spec_demo__both": ASKED} | {f"spec_demo__own{i}": ASKED for i in range(LANE_FRAME_CAP + 1)}
    frame = build_frame(rows, {}, questions_by_spec=asked)
    order = [shown["lane_id"] for shown in frame["lanes"]]
    assert frame["truncated"] and len(order) == LANE_FRAME_CAP
    assert frame["question_places"]["spec_demo__both"]["lane_id"] == order[0]
    assert {place["lane_id"] for place in frame["question_places"].values()} == set(order)
    assert len(frame["question_places"]) == LANE_FRAME_CAP + 1


def test_closed_lane_moved_item_and_unknown_goal():
    first, second = lane(1, SPEC), lane(2)
    assert places([first, second], {SPEC: ASKED}) == {
        SPEC: {"lane_id": "wl-001", "goal_id": None, "goal_title": None, "title": "Item"}}
    assert places([lane(1), lane(2, SPEC)], {SPEC: ASKED})[SPEC]["lane_id"] == "wl-002"
    assert places([{**first, "work_state": "done"}, second], {SPEC: ASKED}) == {}
    missing = lane(1, SPEC)
    missing["_members"][0]["goal_id"] = "g_unread"
    assert places([missing], {SPEC: ASKED})[SPEC]["goal_id"] is None


def test_a_closed_question_store_is_not_an_answer():
    shown = frame_for_reader(build_frame([lane(1, SPEC)], {}, questions_by_spec=None), operator=True)
    assert shown["question_places"] is None
    assert places([lane(1, SPEC)], {}) == {}


def test_each_reader_learns_only_what_it_may_see(tmp_path):
    async def body(env):
        row = await adopt_with_goal(env)
        write_goal(tmp_path, row["lane_id"])
        for name in ("open", "thread", "private"):
            write_item(tmp_path, name)
        await reconcile(env.store, scanner(tmp_path))
        server = await daemon(env)
        asked = {"spec_demo__open": ASKED, "spec_demo__thread": {**ASKED, "shared": False},
                 "spec_demo__private": {**ASKED, "operator": False, "shared": False}}

        async def read():
            return asked
        server.work_lanes.open_questions = read
        operator, _ = await connect(server)
        agent, snapshot = await connect(server, operator=False)
        sent = {}
        server._enqueue = lambda peer, kind, encoded: sent.setdefault(peer, []).append((kind, encoded))
        await server.work_lanes.emit_if_changed()
        both = {operator: {"spec_demo__open", "spec_demo__thread"}, agent: {"spec_demo__open"}}
        for peer, expected in both.items():
            pushed = [encoded for kind, encoded in sent[peer] if kind == "work_lanes.inventory"]
            read_back = (await rpc(server, peer, "list_sessions"))["work_lanes"]
            for frame in (json.loads(pushed[-1]), read_back):
                assert set(frame["question_places"]) == expected
                assert "_operator_places" not in frame
        assert set(snapshot["snapshot"]["work_lanes"]["question_places"] if "snapshot" in snapshot
                   else snapshot["work_lanes"]["question_places"]) == {"spec_demo__open"}
    run(body)


@asynccontextmanager
async def watched(root):
    async with questions(root) as (notify, _):
        calls = []
        notify.on_questions_changed(lambda: calls.append(1))

        async def changed():
            await asyncio.sleep(0)
            seen, calls[:] = bool(calls), []
            return seen
        yield notify, changed


@pytest.mark.asyncio
async def test_audience_follows_the_asker(tmp_path):
    async with questions(tmp_path) as (notify, _):
        await ask(notify)
        entry = (await notify.open_questions_by_spec())[SPEC]
        assert entry["operator"] and entry["shared"]
        call = notify._db.call

        async def rows(method, *args, **kwargs):
            found = await call(method, *args, **kwargs)
            return [{**row, **change} for row in found] if method == "list_agent_questions" else found
        notify._db.call = rows
        for change, expected in (({"origin_thread_id": "thread-one"}, (True, False)),
                                 ({"producer_stream_id": f"fixture:{DIRECT_SESSION_PREFIX}one"}, (False, False))):
            entry = (await notify.open_questions_by_spec())[SPEC]
            assert (entry["operator"], entry["shared"]) == expected


@pytest.mark.asyncio
async def test_every_change_of_a_question_is_told_once_committed(tmp_path):
    async with watched(tmp_path) as (notify, changed):
        db = notify._db
        await ask(notify)
        assert await changed()
        # Reading and plain notices are no change of a question.
        await notify.open_questions_by_spec()
        await db.call("create_notification", producer="fixture", title="Plain", body="Plain")
        assert not await changed()
        await snooze(notify)
        assert await changed()
        await snooze(notify, until=None)
        assert await changed()
        await db.call("transfer_open_questions_for_handoff", LEAD, LEAD, OTHER, OTHER)
        assert await changed()
        await db.call("expire_open_questions_for_producer", OTHER)
        assert await changed()
        await ask(notify, "q-two")
        row = await db.call("get_agent_question", "q-two")
        await changed()
        await db.call("expire_open_question", row["notification_id"], reason="late")
        assert await changed()
        await ask(notify, "q-three")
        await changed()
        reply = await notify.prompt({"type": "prompt.answer", "request_id": "answer", "question_id": "q-three",
                                     "selections": ["yes"], "_auth_context": {"operator_authenticated": True}})
        assert reply["type"] == "prompt.answer.ok", reply
        assert await changed()


@pytest.mark.asyncio
async def test_a_cancelled_caller_does_not_lose_the_change(tmp_path, monkeypatch):
    async with watched(tmp_path) as (notify, changed):
        await ask(notify)
        await changed()
        store, begun, go = notify._db._store, threading.Event(), threading.Event()
        write = store.snooze_agent_question

        def held(*args, **kwargs):
            begun.set()
            assert go.wait(10)
            return write(*args, **kwargs)
        monkeypatch.setattr(store, "snooze_agent_question", held)
        task = asyncio.ensure_future(notify._db.call("snooze_agent_question", "q-one", FUTURE))
        assert await asyncio.to_thread(begun.wait, 10)  # A call cancelled before it begins writes nothing.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        go.set()
        await notify._db._run(lambda: None)  # The write is over. Another call would tell the change itself.
        assert await changed()
        assert (await notify._db.call("get_agent_question", "q-one"))["snoozed_until"]


@pytest.mark.asyncio
async def test_the_opened_store_asks_for_a_list(tmp_path):
    calls = []
    notify = Notify(str(tmp_path / "notifications.db"), sessions=_FakeSessions({}))
    notify.on_questions_changed(lambda: calls.append(1))
    await notify.start()
    try:
        assert calls
    finally:
        await notify.stop()


def test_a_question_alone_sends_one_new_list(tmp_path):
    async def body(env):
        row = await adopt_with_goal(env)
        write_goal(tmp_path, row["lane_id"])
        write_item(tmp_path, "span")
        await reconcile(env.store, scanner(tmp_path))
        server = await daemon(env)
        inventory = server.work_lanes
        inventory.refresh_min_s = 0
        frames = []

        async def broadcast(frame):
            frames.append(frame)
        inventory.broadcast = broadcast
        async with questions(tmp_path) as (notify, _):
            inventory.open_questions = notify.open_questions_by_spec
            notify.on_questions_changed(inventory.request_emit)
            await inventory.emit_if_changed()
            assert frames.pop()["question_places"] == {} and not frames

            async def settled():
                await asyncio.sleep(0)
                while inventory._task is not None and not inventory._task.done():
                    await inventory._task
            await ask(notify)
            await settled()
            assert [set(frame["question_places"]) for frame in frames] == [{SPEC}]
            frames.clear()
            # In Later it keeps its place; once expired it has none.
            await snooze(notify)
            await settled()
            assert frames[-1]["question_places"][SPEC]["lane_id"] == row["lane_id"]
            await notify._db.call("expire_open_questions_for_producer", LEAD)
            await settled()
            assert frames[-1]["question_places"] == {}
    run(body)
