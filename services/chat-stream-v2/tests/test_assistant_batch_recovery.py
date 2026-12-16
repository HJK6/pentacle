"""First-response timers, exclusions and recovery over actual strict dispatches."""
import asyncio
from datetime import datetime
import json
import shlex
from types import SimpleNamespace

import pytest

from assistant_lane_rulings import AssistantLaneRulings
from test_assistant_dispatch_turn_final import run
from test_assistant_owed import ASSISTANT, ROOT, auth, reply
from test_thread_brief import OPERATOR
from test_thread_publish_tags import prepare_ledger, require_tags


async def prepare(h):
    await prepare_ledger(h)
    await require_tags(h)
    for name, value in (("thread.tags.kinds", "goal,lane,management,issue,idea,general_question"),
                        ("thread.first_reply_enforcement", "on")):
        await h.ledger.request("setting.set", {"name": name, "value": value}, OPERATOR)


def test_voice_first_and_turn_end_recover_only_ordinary_inputs():
    async def body(h):
        await prepare(h)
        comp = h.composite
        meta = {"voice": {"duration_s": 2.0},
                "voice_answers": {"version": 1, "recording_id": "rec-1", "blob_sha": "b" * 64,
                                  "duration_s": 2.0, "items": []}}
        await comp.accept_input({"text": "an answer", "optimistic_id": "voice", "request_id": "voice", "meta": meta},
                                operator_principal="operator:fixture")
        for _ in range(100):
            voice = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity="voice")
            if voice["delivery_state"] == "landed":
                break
            await asyncio.sleep(.01)
        assert voice["delivery_state"] == "landed" and await comp._voice_answers_for(voice)
        one, two = await h.route("one"), await h.route("two")
        assert not one["batched_into_dispatch_id"]
        assert two["batched_into_dispatch_id"] == one["dispatch_id"]
        for route in (one, two):
            packet = json.loads(route["route_json"])["direct_envelope"]
            assert "pending-replies" in packet["wire_body"] and "answer all of them" not in packet["wire_body"]
            await h.dispatch_user(route, route["input_identity"] + "-user")
            await h.ingest("ASSIST_TEXT", "done", route["input_identity"] + "-final", final=True)

        def outstanding(conn):
            return [r[0] for r in conn.execute("SELECT body FROM v2_outbound_notices WHERE kind='dispatch_no_reply' "
                                              "AND terminal_at IS NULL AND delivered_at IS NULL")]
        notices = await h.store.submit(outstanding)
        assert len(notices) == 2
        for notice in notices:
            assert "assistant publish" not in notice
            command, = [line for line in notice.splitlines() if line.startswith("agent-orch assistant pending-replies")]
            words = shlex.split(command)[3:]
            request = {words[i][2:].replace("-", "_"): words[i + 1] for i in range(0, len(words), 2)}
            result = await comp.pending_replies(dict(request, _auth_context=auth(h)), actor_stream_id=ROOT)
            assert result["pending_inputs"] == ["one", "two"]
            assert "general_question" in result["enabled_tags"] and "classify" in result["classify_command"]
        classified = await comp.classify(dict(request, _auth_context=auth(h), request_id="pair",
            inputs={m: {"tags": ["issue"]} for m in ("one", "two")}), actor_stream_id=ROOT)
        group, = classified["pass"]["reply_sets"]
        assert group["digest"] in group["ack_command"] and "--owes" not in group["ack_command"]
        assert group["digest"] in group["final_command"]
        ack = reply(h, one)
        ack.update(request_id=ack["request_id"] + ":ack", publish_kind="status", response_state="acknowledged",
                   reply_set=group["digest"])
        accepted = await comp.publish(ack, actor_stream_id=ROOT)
        assert not await h.store.submit(outstanding)
        await h.dispatch_user(two, "again")
        await h.ingest("ASSIST_TEXT", "done", "again-final", final=True)
        assert not await h.store.submit(outstanding)
        now = datetime.fromisoformat(json.loads(two["route_json"])["timings"]["landed_at"]).timestamp()
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=comp, broadcast=None))
        await service._mark_unanswered(now + 301)
        assert [e["reply_to_message_id"] for e in await h.answers() if e["publish_kind"] == "unanswered"] == ["voice"]
        recovery = await comp.pending_replies(dict(request, _auth_context=auth(h)), actor_stream_id=ROOT)
        receipts = recovery["finals_open_passes"][0]["first_responses"]
        for route in (one, two):
            receipt = receipts[route["input_identity"]]
            assert receipt["event_id"] == accepted["event_id"]
            landed = datetime.fromisoformat(json.loads(route["route_json"])["timings"]["landed_at"])
            assert 0 <= (datetime.fromisoformat(receipt["created_at"]) - landed).total_seconds() < 60
        assert not (await h.route("later"))["batched_into_dispatch_id"]

    run(body, strict=True)


def test_late_landing_and_racing_publishers_preserve_the_frozen_set():
    async def body(h):
        await prepare(h)
        earlier = await h.route("earlier", delivery="intent")
        one, two = await h.route("one"), await h.route("two")
        with pytest.raises(ValueError, match="assistant_publish_reply_uncovered"):
            await h.composite.publish(reply(h, earlier, owes="none"), actor_stream_id=ROOT)
        request = dict(dispatch_id=one["dispatch_id"], _auth_context=auth(h))
        comp = h.composite
        saved = await comp.classify(dict(request, request_id="pair",
            inputs={m: {"tags": ["general_question"]} for m in ("one", "two")}), actor_stream_id=ROOT)
        await h.store.update_assistant_composite_route(
            earlier["route_id"], routing_state="resolved", delivery_state="landed",
            dispatch_id=earlier["dispatch_id"], route_target=ROOT, route_target_generation=h.generation)
        pending = await comp.pending_replies(request, actor_stream_id=ROOT)
        assert pending["later_arrivals"] == ["earlier"]
        group, = saved["pass"]["reply_sets"]
        async def publish(route):
            return await comp.publish(reply(h, route, reply_set=group["digest"], owes="none"), actor_stream_id=ROOT)
        results = await asyncio.gather(publish(one), publish(two), return_exceptions=True)
        assert sum(isinstance(result, dict) for result in results) == 1
        assert len(await h.answers()) == 1
        assert (await comp.pending_replies(request, actor_stream_id=ROOT))["pending_inputs"] == ["earlier"]
    run(body, strict=True)
