"""Public handovers use a separate, proved native result turn."""
import json
import time
from types import SimpleNamespace

import pytest

import home_handover as handover
from assistant_lane_rulings import AssistantLaneRulings
from outbound_notices import OutboundNoticeQueue
from test_home_handover import pump
from test_home_handover_drain import mark, notices
from test_home_result import first, result
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import SEAT_B, classify, history, journey_of, pending, query, rpc, say

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def queue(h, monkeypatch):
    monkeypatch.setattr(h.comms, "_ingest_reads", lambda stream: True)
    worker = OutboundNoticeQueue(h.store, h.comms)
    worker.thread_ledger = h.ledger
    return worker


async def begin(h, client, monkeypatch, *, ongoing=True):
    await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
    install_transcript(h, monkeypatch)
    row, own = await say(h, client, "build", text="Check the calendar")
    instructions = (await pending(h, row))["classification_instructions"]
    assert "The service follows up." in instructions
    assert all(word not in instructions for word in ("home_parts", "poll", "--result-for", "agent-orch wake"))
    await classify(h, row, own, {"places": [h.thread], **({"ongoing": True} if ongoing else {})})
    await pump(h)
    part, = (await pending(h, row))["home_parts"]
    return row, part["request_id"]


async def replies(client):
    return [e for e in await history(client, include_thread_origins=True) if e.get("reply_to_message_id") == "build"]


async def checks(h):
    return await query(h, "SELECT * FROM v2_outbound_notices WHERE notice_id LIKE 'home-follow:%'")


async def manual_refused(h, request):
    with pytest.raises(ValueError, match="^home_result_unavailable$"):
        await h.ledger.request("thread.post", result(request), h.lead)
    assert not (await rpc(h, "thread.show", h.lead, thread_id="mine")).get("home_results")
    assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE publication_key LIKE 'thread-post:%'")


@pytest.mark.parametrize("ongoing", [False, True])
def test_new_admissions_never_offer_manual_link(tmp_path, monkeypatch, ongoing):
    async def body(h, client):
        row, request = await begin(h, client, monkeypatch, ongoing=ongoing)
        await manual_refused(h, request)
        await first(h)
        await manual_refused(h, request)
        assert len(await checks(h)) == int(ongoing)
        assert not any("agent-orch wake" in text or "--result-for" in text for _, text in h.tmux.inputs)
    journey_of(tmp_path, monkeypatch, body)


def test_held_no_unanswered_warning(tmp_path, monkeypatch):
    async def body(h, client):
        await begin(h, client, monkeypatch)
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=None))
        before = len(await history(client))
        await service._mark_unanswered(time.time() + 400)
        assert len(await history(client)) == before
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("text", ["Finished", "  That was the COMPLETE result.  ",
                                  "Next update in 4 minutes.", "That was the complete result. More"])
def test_one_isolated_turn(tmp_path, monkeypatch, text):
    async def body(h, client):
        row, request = await begin(h, client, monkeypatch)
        await first(h)
        check, = await checks(h)
        assert request not in check["body"] and "Check the calendar" not in check["body"]
        assert "That was the complete result." in check["body"]
        worker = queue(h, monkeypatch)
        await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 2, await checks(h)
        await native_event(h, SEAT_B, text, "assistant", "second")
        await native_event(h, SEAT_B, "Local", "user", "third")
        await native_event(h, SEAT_B, "Private", "assistant", "fourth")
        for _ in range(2):
            await pump(h)
            await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 2
        assert not await notices(h)
        assert (await mark(h, "build"))[0]["state"] == "answered"
        expected = [] if text.startswith("  ") else [text]
        linked = await replies(client)
        assert [e["text"] for e in linked] == ["Started", *expected]
        assert all(e["raw"]["thread_origin"]["parent"]["message_id"] == "build" for e in linked)
        await manual_refused(h, request)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("interruption", ["earlier", "mixed", "duplicate", "replaced", "taken", "cancel", "error"])
def test_only_the_dedicated_result_turn_can_publish(tmp_path, monkeypatch, interruption):
    from test_thread_overlap import restart
    from store import Store
    import test_send_semantics

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "store.db")))

    async def body(h, client):
        _, request = await begin(h, client, monkeypatch)
        await first(h)
        worker = queue(h, monkeypatch)
        take = dict(message_id="build", thread_id=h.thread, reason="lead_unreachable")
        if interruption == "earlier":
            await native_event(h, SEAT_B, "Other question", "user", "earlier")
        if interruption == "taken":
            await rpc(h, "thread.take-back", h.desk, **take)
        await worker.drain_once(force=True)
        if interruption == "mixed":
            await native_event(h, SEAT_B, "Different question", "user", "mixed")
        if interruption == "replaced":
            await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
            await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        if interruption == "cancel":
            await rpc(h, "thread.take-back", h.desk, **take)
        if interruption == "error":
            from test_codex_setup_opening import normalize
            event = normalize({"type": "event_msg", "timestamp": handover.tags.timestamp(),
                               "payload": {"type": "turn_aborted", "turn_id": "stopped"}}, SEAT_B)
            await h.store.append_session_event(SEAT_B, event, identity="stopped", limit=100)
        await native_event(h, SEAT_B, "Started" if interruption == "duplicate" else "Private", "assistant", "next")
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        for _ in range(2):
            await pump(h)
            await queue(h, monkeypatch).drain_once(force=True)
        assert h.inputs_at(SEAT_B) == (1 if interruption in ("earlier", "taken") else 2)
        assert len(await notices(h)) == 1
        assert [e["text"] for e in await replies(client)] == ["Started"]
        await manual_refused(h, request)
    journey_of(tmp_path, monkeypatch, body)


async def clocked(h, moment, text, identity):
    from datetime import datetime, timezone
    from claude_jsonl_norm import normalize_claude_jsonl_record
    host, name = SEAT_B.split(":", 1)
    event, = normalize_claude_jsonl_record({
        "type": "assistant", "sessionId": "native-" + name, "uuid": identity,
        "timestamp": handover.tags.timestamp(datetime.fromtimestamp(moment, timezone.utc)),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"},
    }, host=host, session_name=name)
    return await h.store.append_session_event(SEAT_B, event, identity=identity, limit=100)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_answer_clock_from_first_final_even_on_late_observation(tmp_path, monkeypatch, offset):
    async def body(h, client):
        await begin(h, client, monkeypatch)
        await first(h)
        await queue(h, monkeypatch).drain_once(force=True)
        _, (part,) = await mark(h, "build")
        state = part["follow"]
        assert state["deadline"] == state["due"] + 86400
        await clocked(h, state["deadline"] + offset, "Result", "later")
        await handover.drain(h.ledger, now=state["deadline"] + 60)
        assert len(await notices(h)) == int(offset > 0)
        assert len(await replies(client)) == 1 + int(offset <= 0)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_deadline_rechecked_at_paste(tmp_path, monkeypatch, offset):
    import home_continuation

    async def body(h, client):
        await begin(h, client, monkeypatch)
        await first(h)
        _, (part,) = await mark(h, "build")
        cutoff = part["follow"]["due"] + 300
        paste = h.tmux.paste

        async def staged(name, text, **options):
            monkeypatch.setattr(home_continuation, "time", SimpleNamespace(time=lambda: cutoff + offset))
            await paste(name, text, **options)

        monkeypatch.setattr(h.tmux, "paste", staged)
        worker = queue(h, monkeypatch)
        await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 1 + int(offset < 0)
        await handover.drain(h.ledger, now=cutoff + 5)
        assert len(await notices(h)) == int(offset >= 0)
    journey_of(tmp_path, monkeypatch, body)


def test_delayed_check_uses_final_time_and_original_deadline(tmp_path, monkeypatch):
    import home_continuation

    async def body(h, client):
        await begin(h, client, monkeypatch)
        await first(h)
        worker = queue(h, monkeypatch)
        await worker.drain_once(force=True)
        moment = time.time()
        await clocked(h, moment, " nEXT upDate in 5 minutes. ", "delay")
        await handover.drain(h.ledger, now=moment + 299)
        _, (part,) = await mark(h, "build")
        state = part["follow"]
        assert abs(state["due"] - moment - 300) < .001
        assert len(state["rounds"]) == len(await checks(h)) == 1
        assert len(await replies(client)) == 1
        await handover.drain(h.ledger, now=moment + 301)
        monkeypatch.setattr(home_continuation, "time", SimpleNamespace(time=lambda: moment + 301))
        await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 3
        await clocked(h, moment + 302, "Next update in 1440 minutes.", "last")
        await handover.drain(h.ledger, now=moment + 303)
        _, (part,) = await mark(h, "build")
        assert part["follow"]["due"] == state["deadline"] == part["follow"]["deadline"]
        await handover.drain(h.ledger, now=state["deadline"])
        assert len(await notices(h)) == 1
        assert len(await checks(h)) == 2
        assert len(await replies(client)) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_fresh_planner_with_one_launcher_and_restart(tmp_path, monkeypatch, provider):
    import machines
    import test_send_semantics
    import test_thread_direct
    from store import Store
    from test_codex_setup_opening import normalize
    from test_home_idea_chat import planner
    from test_thread_overlap import restart
    from thread_filing import ThreadLedgerFiling

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "home.db")))
    monkeypatch.setattr(machines, "load_machines", lambda: [SimpleNamespace(
        is_local=True, codex_bin="/bin/echo" if provider == "codex" else "/absent",
        claude_bin="/bin/echo" if provider == "claude" else "/absent")])

    async def body(h, client):
        async def event(h, stream, text, role, identity):
            if provider == "claude":
                return await native_event(h, stream, text, role, identity)
            record = normalize({"type": "response_item", "timestamp": handover.tags.timestamp(), "payload": {
                "type": "message", "id": identity, "role": role,
                **({"phase": "final_answer"} if role == "assistant" else {}),
                "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}]}}, stream)
            record = await h.store.stamp_event_with_send_receipt(record)
            return await h.store.append_session_event(stream, record, identity=identity, limit=100)

        h.planner_provider = provider
        planner(h, tmp_path, monkeypatch)
        monkeypatch.setattr(test_thread_direct, "native_event", event)
        row, own = await say(h, client, "build", text="Prepare the itinerary")
        await classify(h, row, own, {"places": [{"new": "Travel"}], "ongoing": True})
        await pump(h)
        _, (part,) = await mark(h, "build")
        target = part["binding"]["stream_id"]
        await event(h, target, "I will check the dates", "assistant", "first")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        assert len(await checks(h)) == 1
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await queue(h, monkeypatch).drain_once(force=True)
        assert h.inputs_at(target) == 2
        await event(h, target, "The train leaves on Friday", "assistant", "second")
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await pump(h)
        await pump(h)
        await queue(h, monkeypatch).drain_once(force=True)
        assert h.inputs_at(target) == 2 and len(await checks(h)) == 1
        assert not await notices(h)
        linked = await replies(client)
        assert [r["text"] for r in linked] == ["I will check the dates", "The train leaves on Friday"]
        stream = await history(client, stream_id=target)
        page = await client.rpc("thread_ledger.timeline", thread=part["thread_id"], full=True)
        assert page["entries"]
        assert [e["text"] for e in stream if e.get("text") == "Prepare the itinerary"] == ["Prepare the itinerary"]
        public = json.dumps([linked, stream, page])
        for secret in ("agent-orch wake", "--result-for", "agent-orch thread-ledger", "home_result_unavailable"):
            assert secret not in public
        assert part["request_id"] not in (await checks(h))[0]["body"]
    journey_of(tmp_path, monkeypatch, body)


def test_sibling_takeback_after_first_answer(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SENDER
    from test_thread_home_route import opened
    from thread_filing import ThreadLedgerFiling

    async def body(h, client):
        install_transcript(h, monkeypatch)
        leads = {h.thread: SEAT_B, await opened(h, "Travel"): SENDER}
        for thread, target in leads.items():
            await rpc(h, "thread.lead.set", h.desk, thread_id=thread, stream=target)
        row, own = await say(h, client, "build")
        await classify(h, row, own, {"places": list(leads), "ongoing": True})
        await pump(h)
        for target in leads.values():
            await native_event(h, target, "Starting " + target, "assistant", "start-" + target)
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        assert len(await checks(h)) == 2
        for _ in range(2):
            await rpc(h, "thread.take-back", h.desk, message_id="build", thread_id=h.thread, reason="lead_unreachable")
        await queue(h, monkeypatch).drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 1 and h.inputs_at(SENDER) == 2
        await native_event(h, SENDER, "The result", "assistant", "second")
        await pump(h)
        await pump(h)
        assert len(await notices(h)) == 1
        assert [r["text"] for r in await replies(client)] == ["Starting " + SEAT_B, "Starting " + SENDER, "The result"]
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("race", ["busy", "take_back", "other_input", "mode", "lead", "lost_receipt"])
def test_after_reservation_before_paste(tmp_path, monkeypatch, race):
    import thread_remaining
    from test_thread_home_route import switch

    async def body(h, client):
        _, request = await begin(h, client, monkeypatch)
        await first(h)
        worker = queue(h, monkeypatch)
        paste = h.tmux.paste
        busy = False

        async def staged(name, text, **options):
            nonlocal busy
            if "Follow up on your original task" in text:
                if race == "busy":
                    busy = True
                elif race == "take_back":
                    await rpc(h, "thread.take-back", h.desk, message_id="build", thread_id=h.thread, reason="lead_unreachable")
                elif race == "other_input":
                    await native_event(h, SEAT_B, "Other question", "user", "other")
                elif race == "mode":
                    await switch(h, "off")
                elif race == "lead":
                    await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
                elif race == "lost_receipt":
                    await options["before_body"]()
                    raise RuntimeError("possible input")
            await paste(name, text, **options)

        monkeypatch.setattr(thread_remaining, "working", lambda *args: busy)
        monkeypatch.setattr(h.tmux, "paste", staged)
        await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 1
        monkeypatch.setattr(h.tmux, "paste", paste)
        busy = False
        await pump(h)
        await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 1 + int(race == "busy")
        if race == "busy":
            await native_event(h, SEAT_B, "Completed", "assistant", "later")
        await pump(h, expire=True)
        assert len(await replies(client)) == 1 + int(race == "busy")
        assert len(await notices(h)) == int(race != "busy")
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("outcome", ["silent", "linked", "taken", "mixed", "interrupted"])
def test_hold_lasts_exactly_until_settlement(tmp_path, monkeypatch, outcome):
    import thread_reply_duty as duty
    from test_codex_setup_opening import normalize
    from test_thread_home_route import COMPOSITE_CHAT

    async def body(h, client):
        row, request = await begin(h, client, monkeypatch)

        def held(conn):
            return bool(duty.held(conn, COMPOSITE_CHAT, "build"))

        assert await h.store.read_feature(held)
        await first(h)
        worker = queue(h, monkeypatch)
        await worker.drain_once(force=True)
        if outcome in ("mixed", "interrupted"):
            if outcome == "mixed":
                await native_event(h, SEAT_B, "Separate task", "user", "side")
            else:
                event = normalize({"type": "event_msg", "timestamp": handover.tags.timestamp(),
                                   "payload": {"type": "turn_aborted", "turn_id": "stopped"}}, SEAT_B)
                await h.store.append_session_event(SEAT_B, event, identity="stopped", limit=100)
            await pump(h)
            assert len(await notices(h)) == 1
        else:
            assert await h.store.read_feature(held)
            with pytest.raises(ValueError, match="thread_lead_holds_reply"):
                await h.store.read_feature(lambda c: duty.check_publish(c, COMPOSITE_CHAT, row["dispatch_id"], None))
            with pytest.raises(ValueError, match="home_result_pending"):
                await h.ledger.request("thread.finish", dict(thread_id=h.thread), h.desk)
            if outcome == "taken":
                await rpc(h, "thread.take-back", h.desk, message_id="build", thread_id=h.thread, reason="lead_unreachable")
            else:
                text = "That was the complete result." if outcome == "silent" else "Done"
                await native_event(h, SEAT_B, text, "assistant", "end")
                await pump(h)
        assert not await h.store.read_feature(held)
        await manual_refused(h, request)
        await rpc(h, "thread.finish", h.desk, thread_id=h.thread)
        await pump(h)
        assert len(await replies(client)) == 1 + int(outcome == "linked")
    journey_of(tmp_path, monkeypatch, body)


def test_new_single_answer_is_already_settled(tmp_path, monkeypatch):
    async def body(h, client):
        await begin(h, client, monkeypatch, ongoing=False)
        await first(h)
        with pytest.raises(ValueError, match="home_result_unavailable"):
            await h.ledger.request("thread.take-back", dict(message_id="build", thread_id=h.thread,
                                                            reason="lead_unreachable"), h.desk)
        assert not await checks(h)
    journey_of(tmp_path, monkeypatch, body)


def test_missing_control_proof_does_not_stall_result(tmp_path, monkeypatch):
    from thread_tags import bound_event

    async def body(h, client):
        await begin(h, client, monkeypatch)
        await first(h)
        await queue(h, monkeypatch).drain_once(force=True)
        await native_event(h, SEAT_B, "Next update in 5 minutes.", "assistant", "wait")
        await pump(h)
        _, (part,) = await mark(h, "build")
        pin = part["follow"]["previous"][0]
        monkeypatch.setattr(handover.tags, "bound_event",
                            lambda c, i: None if i == pin else bound_event(c, i))
        await pump(h, expire=True)
        assert len(await notices(h)) == 1
        assert len(await replies(client)) == 1
        assert len(await checks(h)) == 1
    journey_of(tmp_path, monkeypatch, body)
