"""The operator journey across native delivery, desk replies and lifecycle writes."""
import asyncio
import json
from pathlib import Path

import pytest

from sessions import VerbError
from test_assistant_composite_addressing import _run, SEAT_A
from test_thread_brief import GOAL, LANE, OPERATOR
from test_thread_direct import (INPUT, close_lead, direct, install_fake_launcher, install_transcript,
                                native_event, prepare, start_args)
from test_thread_evolution import decide
from test_thread_registry import command, opened, timeline

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def begin(h, monkeypatch):
    _, filing = await prepare(h)
    # The shared brief fixture seeds a different composite from the native send harness.
    def bind_lane(conn):
        with conn:
            conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                         (h.ledger.composite_stream, LANE))
    await h.store.submit(bind_lane)
    install_fake_launcher(h, monkeypatch, [])
    install_transcript(h, monkeypatch)
    h.composite.thread_ledger = h.ledger
    # This wire fixture is also checked against the shared JavaScript request builder.
    frame = json.loads((Path(__file__).resolve().parents[3] / "pentacle-chat-core/tests/direct-start.json").read_text())
    return filing, await h.server.thread_ledger.handle({**frame, "_auth_context": OPERATOR})


def test_private_reply_blocks_cleanup_and_generic_reassignment(tmp_path, monkeypatch):
    async def body(h):
        _, start = await begin(h, monkeypatch)
        tid = start["thread_id"]
        before = await command(h, "show", tid)
        with pytest.raises(ValueError, match="thread_pending_reply"):
            await decide(h, "defer", tid, "wait", due_at="2099-01-01")
        for action in ("lead.clear", "rename", "park", "finish"):
            with pytest.raises(ValueError):
                await command(h, action, tid, title=INPUT)
        with pytest.raises(ValueError, match="thread_direct_unauthorized"):
            await command(h, "retire", tid, caller=dict(OPERATOR, operator_principal="operator:other"),
                          request_id="retire", reason="Closed", expected_revision=before["revision"])
        assert await command(h, "show", tid) == before
        await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
        with pytest.raises(VerbError, match="thread_evolution_disabled"):
            await direct(h, "start", start_args(request_id="another"))
        assert (await direct(h, "start", start_args()))["thread_id"] == tid
        await close_lead(h, start["lead"])
        recovered = await direct(h, "recover", dict(thread_id=tid, request_id="start-one", expected_lead=start["lead"]))
        assert recovered["pending"] and recovered["lead"] != start["lead"]
        assert not h.inputs_at(SEAT_A)
    _run(tmp_path, body, front_desk=True)


async def desk_exchange(h, tid, *, classify=False):
    async def landed(route):
        return {"delivery": "landed"}

    h.composite.dispatch = landed
    stream = h.ledger.composite_stream
    await h.composite.accept_input({"message": "Can we file Composer?", "msg_id": "file", "request_id": "file"},
                                   operator_principal=OPERATOR["operator_principal"])
    async with asyncio.timeout(3):
        while True:
            row = await h.store.get_assistant_composite_route(stream_id=stream, input_identity="file")
            if row and row["delivery_state"] == "landed":
                break
            await asyncio.sleep(0.01)
    if classify:
        await h.composite.classify({
            "request_id": "classify-file", "dispatch_id": row["dispatch_id"],
            "_auth_context": dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A]),
            "inputs": {"file": {"tags": ["thread:" + tid]}},
        }, actor_stream_id=SEAT_A)
    message = dict(type="assistant.publish", request_id="publish:" + row["dispatch_id"], composite_stream_id=stream,
                   dispatch_id=row["dispatch_id"], reply_to_message_id="file", publish_kind="prose",
                   response_state="final", message="Filed", tags=["thread:" + tid],
                   _auth_context=dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A]))
    first = await h.composite.publish(message, actor_stream_id=SEAT_A)
    assert (await h.composite.publish(message, actor_stream_id=SEAT_A))["publication_key"] == first["publication_key"]
    return first["publication_key"]


def test_composer_private_history_reconnect_merge_return_and_finish(tmp_path, monkeypatch):
    from thread_ledger import ThreadLedger
    from thread_reply_duty import return_due

    async def body(h):
        filing, start = await begin(h, monkeypatch)
        tid = start["thread_id"]
        assert (await direct(h, "start", start_args()))["lead"] == start["lead"]
        initial = await command(h, "show", tid, include_context=True)
        assert initial["filing"]["color_key"] == "gray"
        await close_lead(h, start["lead"])
        move = dict(thread_id=tid, request_id="start-one", expected_lead=start["lead"])
        recovered = await direct(h, "recover", move)
        await native_event(h, recovered["lead"]["stream_id"], "Composer done", "assistant", "final-one")
        await filing.tick()
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await command(h, "defer", tid, request_id="old", expected_revision=initial["revision"],
                          reason="Old", due_at="2099-01-01")
        filed = await command(h, "file", tid, home_lane=LANE, goal=GOAL, expected_filing=0)
        assert filed["goal"] == GOAL
        key = await desk_exchange(h, tid)
        duplicate = await direct(h, "start", start_args(request_id="second", input="Composer duplicate"))
        other = duplicate["thread_id"]
        await native_event(h, duplicate["lead"]["stream_id"], "Second done", "assistant", "final-two")
        await filing.tick()
        ordinary = await opened(h, "Public")
        with pytest.raises(ValueError, match="thread_merge_access_conflict"):
            await command(h, "merge.preview", ordinary, survivor_id=tid)

        async def merge(action, request):
            target = await command(h, "show", tid)
            await decide(h, action, other, request, survivor_id=tid, expected_survivor_revision=target["revision"])

        await command(h, "merge.preview", other, survivor_id=tid)
        await merge("merge", "merge-once")
        async def history():
            view = await direct(h, "show", {"thread_id": other})
            return [turn["reply"]["text"] for turn in view["turns"]]
        assert await history() == ["Composer done", "Second done"]
        await merge("merge.undo", "undo")
        assert await history() == ["Second done"]
        await merge("merge", "merge-again")
        parked = await decide(h, "defer", tid, "date", due_at="2000-01-01")
        assert parked["lead"] is None and parked["state"] == "parked"
        restarted = ThreadLedger(server=h.server)
        await restarted.initialize()
        h.server.thread_ledger = h.composite.thread_ledger = h.ledger = restarted
        await return_due(h.composite)
        await return_due(h.composite)
        done = await decide(h, "finish", tid, "done", evidence="Composer done")
        assert done["state"] == "finished" and done["lead"] is None
        assert await history() == ["Composer done", "Second done"]
        entries = await timeline(h, other, full=True)
        assert sum(row["detail"] == "reopened" for row in entries) == 1
        assert sum(row["subject_id"] == key for row in entries) == 1
        desk = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        shared = [entries, await command(h, "list", caller=desk), await command(h, "review", caller=desk)]
        assert all(marker not in json.dumps(shared) for marker in (INPUT, "Composer done", "Second done"))
        assert not h.inputs_at(SEAT_A)
    _run(tmp_path, body, front_desk=True)


def test_return_allows_a_new_turn_without_replaying_history(tmp_path, monkeypatch):
    from thread_reply_duty import return_due

    async def body(h):
        filing, first = await begin(h, monkeypatch)
        tid = first["thread_id"]
        await native_event(h, first["lead"]["stream_id"], "Ready", "assistant", "ready")
        await filing.tick()
        await decide(h, "defer", tid, "tomorrow", due_at="2000-01-01")
        await return_due(h.composite)
        assert len(h.tmux.inputs) == 1
        args = dict(thread_id=tid, request_id="later", input="Continue", expected_lead=None)
        result = await direct(h, "send", args)
        assert result["lead"] and result["lead"] != first["lead"]
        assert result["turns"][0]["reply"]["text"] == "Ready"
        assert (await direct(h, "send", args))["turns"] == result["turns"]
        assert [text for _, text in h.tmux.inputs] == [INPUT, "Continue"]
    _run(tmp_path, body, front_desk=True)


def test_direct_lead_cannot_post_a_private_turn_to_the_desk(tmp_path, monkeypatch):
    import thread_tags

    async def body(h):
        _, start = await begin(h, monkeypatch)
        lead = start["lead"]
        await h.ledger.request("setting.set", {"name": thread_tags.LEAD_PUBLISH_MODE, "value": "post"}, OPERATOR)
        auth = dict(token_verified=True, stream_id=lead["stream_id"], session_generation=lead["generation"])
        with pytest.raises(ValueError, match="thread_direct_unauthorized"):
            await command(h, "post", start["thread_id"], caller=auth, key="private", message=INPUT)
    _run(tmp_path, body, front_desk=True)


def test_desk_files_by_id_and_only_owner_can_compare_private_titles(tmp_path, monkeypatch):
    async def body(h):
        _, start = await begin(h, monkeypatch)
        tid = start["thread_id"]
        desk = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        filed = await command(h, "file", tid, caller=desk, home_lane=LANE, expected_filing=0)
        assert filed["home_lane"] == LANE and INPUT not in json.dumps(filed)
        await command(h, "file", tid, home_lane=None, expected_filing=filed["sequence"])
        with pytest.raises(ValueError, match="thread_filing_locked"):
            await command(h, "file", tid, caller=desk, home_lane=LANE, expected_filing=filed["sequence"])
        other = await direct(h, "start", start_args(request_id="duplicate"))
        await direct(h, "start", start_args(request_id="different", input="Something else"))
        assert not (await command(h, "review", caller=desk))["duplicates"]
        review = await command(h, "review")
        assert review["duplicates"] == [sorted([tid, other["thread_id"]])]
        assert INPUT not in json.dumps(review)
    _run(tmp_path, body, front_desk=True)
