"""A desk rebind changes new intake and owed authority. Only a transfer moves landed work."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from assistant_composite import AssistantComposite
from store import Store
from test_assistant_hot_rebind import A, B, CHAT, _config, _request, _seat, record_handoff_proof
from test_assistant_dispatch_turn_final import Harness
from thread_ledger import ThreadLedger
from test_thread_brief import OPERATOR


def auth(stream, generation):
    return dict(stream_id=stream, session_generation=generation, token_verified=True)


@asynccontextmanager
async def desk(path):
    store = Store(str(path))
    store.start()
    composite = None
    try:
        async def dispatch(route):
            return {"delivery": "landed"}

        async def actor(stream):
            row = await store.fetch_session(*stream.split(":")) or await _seat(store, stream)
            return auth(stream, row["session_generation"])

        a, b = await actor(A), await actor(B)
        config = replace(_config(a["session_generation"]), strict_publication_default=True)
        composite = AssistantComposite(store, config=config, dispatch=dispatch)
        await composite.load_binding()
        await composite.ensure_projection()
        ledger = composite.thread_ledger = ThreadLedger(store, composite)
        await ledger.initialize()
        for name in ("thread.tags.required", "thread.first_reply_enforcement"):
            await ledger.request("setting.set", {"name": name, "value": "on"}, OPERATOR)
        yield Harness(store, composite, a["session_generation"]), a, b
    finally:
        if composite:
            await composite.stop()
        store.stop()


@pytest.mark.parametrize("move", ["before_classification", "after_classification", "after_final"])
def test_rebind_isolates_intake_and_recovers_one_obligation(tmp_path, monkeypatch, move):
    monkeypatch.setenv("PENTACLE_ASSISTANT_OWES_REQUIRED", "1")
    path = tmp_path / "sessions.db"

    async def run():
        async with desk(path) as (h, a, b):
            comp = h.composite
            one, two = await h.route("one"), await h.route("two")
            d = one["dispatch_id"]
            key = "publish:" + d
            pending = dict(dispatch_id=d, _auth_context=a)
            tags = ["goal:epic_example"]
            classify = dict(pending, request_id="first", inputs={i: {"tags": tags} for i in ("one", "two")})
            final = dict(pending, request_id=key, composite_stream_id=CHAT, reply_to_message_id="one",
                         reply_to_message_ids=["one", "two"], publish_kind="prose", response_state="final",
                         message="The result", tags=tags, owes="none")
            promise = dict(final, owes="follow up", owes_lane="wl-example")
            if move != "before_classification":
                assert (await comp.classify(classify, actor_stream_id=A))["status"] == "committed"
            if move == "after_final":
                accepted = await comp.publish(promise, actor_stream_id=A)
            await record_handoff_proof(h.store, B, A)
            receipt = await comp.rebind(_request("move", 0, B), actor_stream_id=B)
            assert receipt["new_binding"]["generation"] == b["session_generation"]
            other = await h.route("three")
            assert other["route_target"] == B
            assert (await comp.pending_replies(dict(dispatch_id=other["dispatch_id"], _auth_context=b),
                                               actor_stream_id=B))["pending_inputs"] == ["three"]
            with pytest.raises(ValueError, match="unverified"):
                await comp.pending_replies(dict(pending, _auth_context=b), actor_stream_id=B)
            with pytest.raises(ValueError, match="generation_unverified"):
                await comp.classify(dict(classify, _auth_context=auth(A, "expired")), actor_stream_id=A)
            if move == "after_final":
                replay = await comp.publish(promise, actor_stream_id=A)
                assert replay["duplicate"] and replay["event_id"] == accepted["event_id"]
                assert replay["owed_id"] == accepted["owed_id"]
                assert len((await comp.owed.request("list", {}, b))["items"]) == 1
                return
            if move == "before_classification":
                assert (await comp.classify(classify, actor_stream_id=A))["status"] == "committed"
            with pytest.raises(ValueError, match="unverified"):
                await comp.publish(dict(final, reply_to_message_ids=["one", "three"]), actor_stream_id=A)
            for mutation in (promise, dict(final, closes=["owed-existing"]), dict(final, owes_due="+1h")):
                with pytest.raises(ValueError, match="assistant_owed_unauthorized"):
                    await comp.publish(mutation, actor_stream_id=A)
            assert not await h.answers()
            ack = dict(final, request_id=key + ":ack", publish_kind="status", response_state="acknowledged")
            del ack["owes"]
            await comp.publish(ack, actor_stream_id=A)

        # Restart between acknowledgment and tell. Only the bound desk can open the obligation.
        async with desk(path) as (h, a, b):
            recovered = await h.composite.pending_replies(pending, actor_stream_id=A)
            handoff, = recovered["finals_open_passes"]
            assert handoff["acknowledgment_keys"] == [key + ":ack"]
            assert handoff["remaining_finals"] == ["one", "two"]
            args = dict(publication_key=key + ":ack", label="follow up", lane_id="wl-example")
            with pytest.raises(ValueError, match="assistant_owed_unauthorized"):
                await h.composite.owed.request("open", args, a)
            item = (await h.composite.owed.request("open", args, b))["item"]
            assert item["source_ids"] == ["one", "two"]

        # Restart after the open, before its receipt reaches the sender.
        async with desk(path) as (h, a, b):
            comp = h.composite
            assert (await comp.owed.request("open", args, b))["item"]["owed_id"] == item["owed_id"]
            assert len((await comp.owed.request("list", {}, b))["items"]) == 1
            delivered = await comp.publish(final, actor_stream_id=A)
            assert delivered["closed_dispatch_ids"] == [two["dispatch_id"]]
            close = dict(owed_id=item["owed_id"], delivered_by=key)
            with pytest.raises(ValueError, match="assistant_owed_unauthorized"):
                await comp.owed.request("close", close, a)
            assert (await comp.owed.request("close", close, b))["item"]["closed_ref"] == key
            assert not (await comp.owed.request("list", {}, b))["items"]
            assert len(await h.answers()) == 2
    asyncio.run(run())


def test_committed_transfer_recovers_original_pass(tmp_path, monkeypatch):
    from test_assistant_transfer_route_continuity import (
        fixture, claim_bundle, prepare_bundle, OLD, admit_landed, CHAT as chat,
    )
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")

    async def run():
        async with fixture(tmp_path, authority=True) as (store, server, comp, gateway, _, __):
            comp.thread_ledger = ThreadLedger(store, comp)
            await comp.thread_ledger.initialize()
            row, _, old, _ = await claim_bundle(store, server, gateway, comp)
            saved = await comp.classify(dict(dispatch_id="dispatch-move", request_id="before", _auth_context=old,
                                             inputs={"operator-move": {"tags": ["goal:epic_example"]}}),
                                        actor_stream_id=OLD)
            parts = await prepare_bundle(store, server, row)
            fd = next(p for p in parts if p["source"] == OLD)
            row = await server.host_transfer.commit(row)
            await server.host_transfer.project_and_cleanup(row)
            target, gen = fd["target"], fd["target_generation"]
            new = auth(target, gen)
            await admit_landed(store, comp, seat=target, generation=gen, input_id="other", dispatch_id="new",
                               text="New input", principal="operator:" + gateway.ceremony.cid)
            request = dict(dispatch_id="dispatch-move", _auth_context=new)
            pending = await comp.pending_replies(request, actor_stream_id=target)
            assert pending["owner"] == [OLD, old["session_generation"]]
            assert pending["unfinished_pass"]["members"] == ["operator-move"]
            assert pending["later_arrivals"] == []
            result = await comp.publish(dict(request, composite_stream_id=chat, request_id="publish:dispatch-move",
                reply_to_message_id="operator-move", reply_set=saved["pass"]["reply_sets"][0]["digest"],
                publish_kind="prose", response_state="final", message="Transferred", owes="none",
                tags=["goal:epic_example"]), actor_stream_id=target)
            assert result["event_id"]
    asyncio.run(run())
