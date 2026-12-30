"""Returns, corrections and delivery boundaries of an individual Home input."""
import json
from types import SimpleNamespace

import pytest

import home_handover
import thread_tags as tags
from test_assistant_composite_addressing import SEAT_A, SENDER
from test_home_handover import pump
from test_home_result import deliver, first, result
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import (COMPOSITE_CHAT, SEAT_B, classify, desk_answer, history, journey_of, opened,
                                    pending, query, rpc, say, seat)
from thread_filing import ThreadLedgerFiling

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.mark.parametrize("action", ["thread.park", "thread.finish"])
def test_unavailable_fixed_place_returns_only_that_input(tmp_path, monkeypatch, action):
    async def body(h, client):
        await deliver(h, client, monkeypatch, ongoing=False)
        await first(h)
        answer, = [e for e in await history(client, include_thread_origins=True)
                   if e.get("reply_to_message_id") == "build"]
        await rpc(h, action, thread_id=h.thread)
        row, own = await say(h, client, "follow", text="When?", reply_to_message_id=answer["message_id"])
        other, _ = await say(h, client, "other", text="Good morning")
        view = await pending(h, row)
        assert view["fixed_places"] == {"follow": [h.thread]}
        assert view["classification_template"]["follow"] == {"tags": ["thread:" + own], "places": [h.thread]}
        unrelated = {"tags": ["thread:" + own], "places": []}
        for places in ([], [{"new": "Redirect"}]):
            await classify(h, row, own, {"places": places}, other=unrelated, error="home_places_conflict")
        saved = await classify(h, row, own, {"places": [h.thread]}, other=unrelated)
        assert saved["pass"]["members"] == ["other"]
        await pump(h)
        await pump(h)
        await desk_answer(h, other)
        view = await pending(h, row)
        assert view["returned_inputs"] == ["follow"]
        assert view["classification_template"] == {"follow": {"tags": ["thread:" + own]}}
        part, = view["home_parts"]
        assert part["thread_id"] == h.thread and part["state"] == "returned" and part["reason"] == "lead_unavailable"
        links, = await query(h, "SELECT thread_ids_json FROM v2_assistant_thread_links WHERE message_id='follow'")
        assert json.loads(links["thread_ids_json"]) == [h.thread]
        await classify(h, row, own, {"tags": ["thread:" + own, "idea"]}, request="returned")
        await desk_answer(h, row)
        assert h.inputs_at(SEAT_B) == 1
        assert len(await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")) == 1
        assert not await query(h, "SELECT 1 FROM v2_home_discussions")
    journey_of(tmp_path, monkeypatch, body)


async def correct(h, row, own, method, tag, *, request="classify"):
    key, dispatch = row["input_identity"], row["dispatch_id"]
    if method == "ledger":
        from store_routing import sync_pending_correction_conn
        def change(conn):
            with conn:
                sync_pending_correction_conn(conn, ("operator_message", COMPOSITE_CHAT, key),
                                             [("thread", own), (tag, "")], None)
        await h.store.submit(change)
        return {}
    async with seat(h, SEAT_A) as desk:
        return await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                          request_id=request + ":" + dispatch, correct=True, expected_revision=1,
                          inputs={key: {"tags": ["thread:" + own, tag]}})


@pytest.mark.parametrize("method", ["ledger", "classify"])
def test_inline_correction_cannot_invent_placement(tmp_path, monkeypatch, method):
    async def body(h, client):
        row, own = await say(h, client, "inline")
        await classify(h, row, own, {"places": []})
        before = (await pending(h, row))["unfinished_pass"]
        links = "SELECT * FROM v2_assistant_thread_links WHERE message_id='inline'"
        original = await query(h, links)
        for tag in ("idea", "issue"):
            if method == "ledger":
                async with seat(h, SEAT_A) as desk:
                    protected = await desk("thread_ledger.tag.add", subject="operator_message:inline", tag=tag)
                assert protected["error_code"] == "thread_subject_not_found"
                assert (await pending(h, row))["unfinished_pass"] == before
                with pytest.raises(ValueError, match="home_work_requires_thread"):
                    await correct(h, row, own, method, tag)
            else:
                refusal = await correct(h, row, own, method, tag)
                assert refusal.get("error_code") == "home_work_requires_thread", refusal
            assert (await pending(h, row))["unfinished_pass"] == before
            current = await h.store.read_feature(lambda c: tags.live_tags(c, ("operator_message", COMPOSITE_CHAT, "inline")))
            assert current == [("thread", own)]
            assert await query(h, links) == original
            assert not await query(h, "SELECT 1 FROM v2_home_discussions")
            assert h.inputs_at(SEAT_B) == 0
        changed = await correct(h, row, own, method, "management")
        assert not changed.get("error_code"), changed
        updated = (await pending(h, row))["unfinished_pass"]
        assert updated["revision"] == 2 and updated["classification"]["inline"]["places"] == []
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("method", ["ledger", "classify"])
def test_only_the_returned_input_can_be_corrected_without_a_new_place(tmp_path, monkeypatch, method):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "back")
        await classify(h, row, own, {"places": [h.thread]})
        # Loss after admission still returns this exact input to the desk.
        await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
        await pump(h)
        assert (await pending(h, row))["returned_inputs"] == ["back"]
        await classify(h, row, own, {}, request="returned")
        updated = await correct(h, row, own, method, "idea", request="returned")
        assert not updated.get("error_code"), updated
        view = await pending(h, row)
        assert view["unfinished_pass"]["revision"] == 2
        assert "idea" in view["unfinished_pass"]["classification"]["back"]["tags"]
        part, = view["home_parts"]
        assert part["thread_id"] == h.thread and part["state"] == "returned"
        assert not await query(h, "SELECT 1 FROM v2_home_discussions")
        assert h.inputs_at(SEAT_B) == 0
    journey_of(tmp_path, monkeypatch, body)


def test_exact_post_between_native_answer_and_home_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(home_handover, "NEW_PART", {})  # Earlier explicit-result receipt.
    async def body(h, client):
        _, request = await deliver(h, client, monkeypatch)
        await native_event(h, SEAT_B, "I started", "assistant", "first")
        await ThreadLedgerFiling(h.ledger).tick()
        prior = await rpc(h, "thread.post", h.lead, thread_id=h.thread, key="done", message="Finished")
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='build'")
        await pump(h)
        for _ in range(2):
            saved = await rpc(h, "thread.post", h.lead, **result(request))
            assert saved["duplicate"] and saved["event_id"] == prior["event_id"] and saved["home_event_id"]
        replies = [r for r in await history(client, include_thread_origins=True) if r.get("reply_to_message_id") == "build"]
        assert [r["text"] for r in replies] == ["I started", "Finished"]
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE publication_key LIKE 'thread-post:%'")) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("boundary", ["next", "new", "admission", "pane"])
def test_delivery_deadline_at_send(tmp_path, monkeypatch, boundary):
    async def body(h, client):
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        places = [h.thread]
        if boundary == "next":
            second = await opened(h, "Second")
            await rpc(h, "thread.lead.set", h.desk, thread_id=second, stream=SENDER)
            places.append(second)
        if boundary == "new":
            from test_home_idea_chat import CODEX, planner
            h.planner_provider = "codex"
            await rpc(h, "setting.set", name=tags.PLANNER, value=CODEX)
            pane = planner(h, tmp_path, monkeypatch)
            places.append({"new": "Second"})
        row, own = await say(h, client, "clock")
        await classify(h, row, own, {"places": places})
        mark, = await query(h, "SELECT decided_at FROM v2_home_route_marks WHERE message_id='clock'")
        decision = tags.instant(mark["decided_at"]).timestamp()
        now = decision + 299
        monkeypatch.setattr(home_handover, "time", SimpleNamespace(time=lambda: now))
        send = h.comms.send

        async def delayed(msg):
            nonlocal now
            if boundary == "admission":
                now = decision + 300
            reply = await send(msg)
            now = decision + 301
            return reply

        if boundary == "pane":
            paste = h.tmux.paste
            async def delayed_paste(name, text, **options):
                nonlocal now
                now = decision + 300
                await paste(name, text, **options)
            monkeypatch.setattr(h.tmux, "paste", delayed_paste)
        monkeypatch.setattr(h.comms, "send", delayed)
        await pump(h)
        await pump(h)
        parts = (await pending(h, row))["home_parts"]
        assert parts[-1]["state"] == "returned" and parts[-1]["reason"] == "timeout"
        assert h.inputs_at(SENDER) == 0 and h.inputs_at(SEAT_B) == int(len(places) == 2)
        if len(places) == 2:
            assert parts[0]["state"] == "landed"
        if boundary == "new":
            assert pane.created == 0
    journey_of(tmp_path, monkeypatch, body)


def test_confirmed_opening_recovered_after_delivery_deadline(tmp_path, monkeypatch):
    import asyncio
    import home_discussion
    from test_home_idea_chat import CODEX, planner

    async def body(h, client):
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=tags.PLANNER, value=CODEX)
        pane = planner(h, tmp_path, monkeypatch)
        row, own = await say(h, client, "opening")
        await classify(h, row, own, {"places": [{"new": "Travel"}]})
        mark, = await query(h, "SELECT decided_at FROM v2_home_route_marks WHERE message_id='opening'")
        decision = tags.instant(mark["decided_at"]).timestamp()
        with monkeypatch.context() as scope:
            def interrupted(*args):
                raise asyncio.CancelledError()
            scope.setattr(home_discussion, "_expose", interrupted)
            with pytest.raises(asyncio.CancelledError):
                await pump(h)
        await home_handover.drain(h.ledger, now=decision + 301)
        part, = (await pending(h, row))["home_parts"]
        assert part["state"] == "landed"
        item, = await query(h, "SELECT target FROM v2_home_discussions WHERE input_id='opening'")
        assert h.inputs_at(item["target"]) == pane.created == 1
        await native_event(h, item["target"], "Yes", "assistant", "first")
        await ThreadLedgerFiling(h.ledger).tick()
        await home_handover.drain(h.ledger, now=decision + 302)
        assert (await pending(h, row))["home_parts"][0]["state"] == "answered"
    journey_of(tmp_path, monkeypatch, body)
