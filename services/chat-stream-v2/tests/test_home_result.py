"""A continuing Home request keeps its first answer. The service asks the same lead for the result once it is due."""
from datetime import datetime, timedelta, timezone
import inspect
import json
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest

import home_handover as handover
import home_results
import thread_remaining
import thread_tags
import thread_turns
from outbound_notices import OutboundNoticeQueue
from sessions import VerbError
from test_home_handover import WORDS, pump
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import SEAT_B, classify, history, journey_of, opened, pending, query, rpc, say, switch
from thread_filing import ThreadLedgerFiling

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def deliver(h, client, monkeypatch, ongoing=True):
    await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
    install_transcript(h, monkeypatch)
    row, own = await say(h, client, "build", text=WORDS)
    await classify(h, row, own, {"places": [h.thread], "ongoing": ongoing})
    await pump(h)
    part, = (await pending(h, row))["home_parts"]
    return row, part["request_id"]


async def first(h):
    await native_event(h, SEAT_B, "Started", "assistant", "first")
    await ThreadLedgerFiling(h.ledger).tick()
    await pump(h)


async def ask(h, monkeypatch, at=None):
    """One duty tick and one pass of the notice queue, as the service runs them."""
    if at is not None:
        monkeypatch.setattr(home_results, "time", SimpleNamespace(time=lambda: at))
    monkeypatch.setattr(h.comms, "_ingest_reads", lambda stream: True)
    await handover.drain(h.ledger, now=at)
    queue = OutboundNoticeQueue(h.store, h.comms)
    queue.thread_ledger = h.ledger
    await queue.drain_once(force=True)


async def answer(h, text, identity, moment, stream=SEAT_B):
    """A final of this lead at an exact time."""
    from claude_jsonl_norm import normalize_claude_jsonl_record
    host, name = stream.split(":", 1)
    event, = normalize_claude_jsonl_record({
        "type": "assistant", "sessionId": "native-" + name, "uuid": identity,
        "timestamp": handover.tags.timestamp(datetime.fromtimestamp(moment, timezone.utc)),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"},
    }, host=host, session_name=name)
    await h.store.append_session_event(stream, event, identity=identity, limit=100)


async def linked(client, key="build"):
    return [e["text"] for e in await history(client, include_thread_origins=True) if e.get("reply_to_message_id") == key]


async def questions(h):
    return await query(h, "SELECT * FROM v2_outbound_notices WHERE notice_id LIKE 'home-question:%' ORDER BY created_at")


async def returns(h):
    return await query(h, "SELECT body FROM v2_outbound_notices WHERE kind='thread_lead_return'")


async def restarted(h):
    from test_thread_overlap import restart
    h.composite.thread_ledger, _ = await restart(h, h.ledger)
    h.ledger = h.composite.thread_ledger


@pytest.fixture
def durable(tmp_path, monkeypatch):
    from store import Store
    import test_send_semantics
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "store.db")))


def test_helper_finishes_privately_and_the_due_question_brings_one_result(tmp_path, monkeypatch, durable):
    """The second timed job. The lead asked for an hour, its helper finished two minutes later in private."""
    async def body(h, client):
        row, request = await deliver(h, client, monkeypatch)
        await first(h)
        await restarted(h)
        await ask(h, monkeypatch)
        question, = await questions(h)
        assert question["recipient_stream_id"] == SEAT_B and h.inputs_at(SEAT_B) == 2
        assert "Blue 🌊 is missing." in question["body"] and request not in question["body"]
        assert "check" not in question["body"]
        now = time.time()
        await answer(h, "Next update in 60 minutes.", "later", now)
        await ask(h, monkeypatch, now + 1)
        assert (await pending(h, row))["home_parts"][0]["state"] == "result_open"
        # A helper report, a wake or another conversation between two questions changes nothing.
        await native_event(h, SEAT_B, "Private helper report", "user", "helper")
        await native_event(h, SEAT_B, "Private note", "assistant", "noted")
        await restarted(h)
        await ask(h, monkeypatch, now + 3500)
        assert h.inputs_at(SEAT_B) == 2 and not await returns(h)
        await ask(h, monkeypatch, now + 3601)
        assert h.inputs_at(SEAT_B) == 3 and len(await questions(h)) == 2
        await restarted(h)
        await answer(h, "The train leaves on Friday", "result", now + 3700)
        await answer(h, "Unrelated later words", "extra", now + 3710)
        for _ in range(2):
            await restarted(h)
            await ask(h, monkeypatch, now + 3720)
        assert await linked(client) == ["Started", "The train leaves on Friday"]
        assert h.inputs_at(SEAT_B) == 3 and not await returns(h)
        assert (await pending(h, row))["home_parts"][0]["state"] == "answered"
        assert "Private" not in json.dumps(await history(client, include_thread_origins=True))
        await rpc(h, "thread.finish", h.desk, thread_id=h.thread)
    journey_of(tmp_path, monkeypatch, body)


def test_the_page_hides_the_same_three_sentences_that_the_service_gives():
    """The service and the shared chat code each hold them. They must not drift apart."""
    from launch import PRIVATE_WORK_INSTRUCTION, VISIBLE_SESSION_METADATA_INSTRUCTION
    code = (Path(__file__).resolve().parents[3] / "pentacle-chat-core/src/services/privateTurns.ts").read_text(encoding="utf-8")
    line, = re.findall(r"^const FIXED_LAST_LINE = /\^\(\?:(.+)\)\$/;$", code, re.M)
    given = ("Next update in 60 minutes.", home_results.COMPLETE, "Nothing new.")
    assert given[0] in inspect.getsource(home_results) and f"this last line: {given[2]}" in PRIVATE_WORK_INSTRUCTION
    assert [next(i for i, words in enumerate(line.split("|")) if re.fullmatch(words, text.lower().rstrip("."))) for text in given] == [1, 2, 0]
    assert len(line.split("|")) == 3
    assert f"end your first turn with exactly this line: {given[2]}" in VISIBLE_SESSION_METADATA_INSTRUCTION
    assert thread_turns.START_REPLY == given[2]
    # The saved history leaves them out by the same sentences and the same notices.
    assert line == thread_turns.LAST_LINE.pattern
    kinds, = re.findall(r"^const PRIVATE_NOTICE = /\^\(\?:(.+)\)/;$", code, re.M)
    assert f":(?:{kinds})" in thread_turns.PRIVATE_NOTICE.pattern


async def checked(h, client, monkeypatch, *checks, state="open"):
    """The result question of a thread with these checks, and the lines and key of the command in it."""
    _, request = await deliver(h, client, monkeypatch)
    await first(h)
    source = dict(subject_kind="direct_message", subject_stream=SEAT_B, subject_id=request)
    await rpc(h, "thread.update", h.lead, thread_id=h.thread, key="saved", changes=[
        dict(kind="objective", text="Find the train", source=source),
        *(dict(kind="check", check_id=name, text=text, state=state, source=source) for name, text in checks)])
    await ask(h, monkeypatch)
    question, = await questions(h)
    key, body = "result-" + question["notice_id"].split(":")[1][:16], question["body"]
    assert (f"thread update {h.thread} --key {key} --json <<'END'" in body) is (state == "open") and h.inputs_at(SEAT_B) == 2
    assert ("<<'END'\n[]\nEND\n{" in body) is (state == "open")
    return body, key, [json.loads(line) for line in body.splitlines() if line.startswith("{")]


async def states(h):
    return {check["check_id"]: check["state"] for check in
            (await rpc(h, "thread.status", h.lead, thread_id=h.thread))["current"]["checks"]}


@pytest.mark.parametrize("state", ["open", "met"])
@pytest.mark.parametrize("others", [[], [("permission", "Obtain approval for the shipment")]])
def test_the_command_of_the_question_ticks_only_what_the_lead_chooses(tmp_path, monkeypatch, state, others):
    async def body(h, client):
        names = ["result", *dict(others)]

        async def save(key, changes):
            await rpc(h, "thread.update", h.lead, thread_id=h.thread, key=key, changes=changes)
        text, key, rows = await checked(h, client, monkeypatch, ("result", "Deliver the finished count"), *others, state=state)
        assert ("tick the open checks" in text and "If it finishes none, skip" in text) is (state == "open")
        assert [(row["check_id"], row["state"]) for row in rows] == [(name, "met") for name in names if state == "open"]
        if state == "open":
            # Copied as it stands the command saves nothing.
            with pytest.raises(VerbError):
                await save(key, [])
            assert await states(h) == dict.fromkeys(names, "open")
            # What was ticked while the question waited stays ticked, because the lead sends only its own lines.
            await save("meanwhile", rows[1:]) if others else None
            await save(key, rows[:1])
        assert await states(h) == dict.fromkeys(names, "met")
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("chosen", ["result", "permission"])
def test_an_unfinished_check_stays_open(tmp_path, monkeypatch, chosen):
    async def body(h, client):
        _, key, rows = await checked(h, client, monkeypatch, ("result", "Deliver the finished count"),
                                     ("permission", "Obtain approval for the shipment"))
        await rpc(h, "thread.update", h.lead, thread_id=h.thread, key=key, changes=[r for r in rows if r["check_id"] == chosen])
        assert await states(h) == {name: "met" if name == chosen else "open" for name in ("result", "permission")}
    journey_of(tmp_path, monkeypatch, body)


def test_the_question_leaves_no_open_check_out_silently(tmp_path, monkeypatch):
    async def body(h, client):
        names = ["result", *(f"stand{n}" for n in range(5))]
        text, _, rows = await checked(h, client, monkeypatch, *((name, name) for name in names))
        assert [row["check_id"] for row in rows] == names[1:]
        assert f"1 more is open. See all with agent-orch thread-ledger thread status {h.thread} --json" in text
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("text, copied", [("  Finished\n", True), ("that was the COMPLETE result", False),
                                          ("That was the complete result.", False),
                                          ("**“That was the complete result.”**", False)])
def test_the_answer_settles_the_result(tmp_path, monkeypatch, text, copied):
    async def body(h, client):
        row, _ = await deliver(h, client, monkeypatch)
        await first(h)
        with pytest.raises(ValueError, match="home_result_pending"):
            await h.ledger.request("thread.finish", dict(thread_id=h.thread), h.desk)
        await ask(h, monkeypatch)
        await native_event(h, SEAT_B, text, "assistant", "second")
        for _ in range(2):
            await ask(h, monkeypatch)
        assert await linked(client) == ["Started", *([text] if copied else [])]
        assert h.inputs_at(SEAT_B) == 2 and not await returns(h)
        assert (await pending(h, row))["home_parts"][0]["state"] == "answered"
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("text", ["**Next update in 60 minutes.**", " “next  update\nin 60 minutes” "])
def test_more_time_is_no_result(tmp_path, monkeypatch, text):
    async def body(h, client):
        await deliver(h, client, monkeypatch)
        await first(h)
        await ask(h, monkeypatch)
        now = time.time()
        await answer(h, text, "later", now)
        await ask(h, monkeypatch, now + 3500)
        assert await linked(client) == ["Started"] and h.inputs_at(SEAT_B) == 2
        await ask(h, monkeypatch, now + 3601)
        await answer(h, "Finished", "result", now + 3700)
        await ask(h, monkeypatch, now + 3701)
        assert await linked(client) == ["Started", "Finished"] and not await returns(h)
    journey_of(tmp_path, monkeypatch, body)


def test_a_question_that_may_have_arrived_is_not_repeated(tmp_path, monkeypatch, durable):
    async def body(h, client):
        await deliver(h, client, monkeypatch)
        await first(h)
        paste = h.tmux.paste

        async def lost(name, text, **options):
            await options["before_body"]()
            h.tmux.inputs.append((name, text))
            raise RuntimeError("receipt lost")

        monkeypatch.setattr(h.tmux, "paste", lost)
        await ask(h, monkeypatch)
        monkeypatch.setattr(h.tmux, "paste", paste)

        def settle(conn):
            with conn:
                conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='unproved_after_deadline',
                    lease_owner=NULL WHERE notice_id LIKE 'home-question:%'""", (thread_tags.timestamp(),))
        await h.store.submit(settle)
        for _ in range(3):
            await ask(h, monkeypatch)
        assert h.inputs_at(SEAT_B) == 2 and len(await returns(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_a_single_answer_is_never_asked_again(tmp_path, monkeypatch):
    async def body(h, client):
        await deliver(h, client, monkeypatch, ongoing=False)
        await first(h)
        await ask(h, monkeypatch, time.time() + 90000)
        assert not await questions(h) and not await returns(h)
        with pytest.raises(ValueError, match="home_result_unavailable"):
            await h.ledger.request("thread.take-back", dict(message_id="build", thread_id=h.thread,
                                                            reason="lead_unreachable"), h.desk)
    journey_of(tmp_path, monkeypatch, body)


UNCLEAR = {"repeated": " Started ", "empty": " ", "hours": "Next update in 1 hour.", "clock": "Next update at 19:00Z.",
           "colon": "**Next update**: 60 minutes", "before": "The report is ready: 42 pages. Next update in 60 minutes.",
           "after": "Next update in 60 minutes. The helper is still reading.",
           "complete": "That was the complete result. The report has 42 pages.",
           "inside": "The page still says next update in 5 minutes, so I wait",
           "nothing": "**Nothing new.**", "nothing yet": "Nothing new yet\u2026"}


@pytest.mark.parametrize("cause", ["mixed", *UNCLEAR, "lead", "take-back", "off", "access", "late", "silent"])
def test_an_unclear_result_returns_to_the_desk_once(tmp_path, monkeypatch, durable, cause):
    import home_discussion

    async def body(h, client):
        row, request = await deliver(h, client, monkeypatch)
        await first(h)
        await ask(h, monkeypatch)
        now, text = time.time(), "Finished"
        if cause == "mixed":
            await native_event(h, SEAT_B, "And check Tuesday", "user", "other")
        elif cause == "lead":
            await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
            await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        elif cause == "take-back":
            for _ in range(2):
                await rpc(h, "thread.take-back", h.desk, message_id="build", thread_id=h.thread, reason="lead_unreachable")
        elif cause == "off":
            await switch(h, "off")
            await pump(h)
            await switch(h, "on")
        elif cause == "access":
            principal = await h.store.read_feature(
                lambda c: home_discussion.source(c, h.ledger.composite_stream, "build")[1])
            h.server.operator_credential_registry.revoke(principal.removeprefix("operator:"))
        elif cause in UNCLEAR:
            text = UNCLEAR[cause]
        if cause != "silent":
            await answer(h, text, "second", now + (90000 if cause == "late" else 1))
        for step in range(3):
            await restarted(h)
            await ask(h, monkeypatch, now + (90001 if cause in ("late", "silent") else 2) + step)
        note, = await returns(h)
        assert "build" in note["body"] and request in note["body"] and h.thread in note["body"]
        if cause != "access":
            assert await linked(client) == ["Started"]
            assert (await pending(h, row))["home_parts"][0]["state"] == "result_returned"
        assert h.inputs_at(SEAT_B) == 2
        await rpc(h, "thread.finish", h.desk, thread_id=h.thread)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("race", ["busy", "input", "take-back", "off", "lead", "lost"])
def test_the_last_check_before_the_question(tmp_path, monkeypatch, race):
    async def body(h, client):
        await deliver(h, client, monkeypatch)
        await first(h)
        busy, paste = False, h.tmux.paste

        async def staged(name, text, **options):
            nonlocal busy
            if race == "busy":
                busy = True
            elif race == "input":
                await native_event(h, SEAT_B, "Other question", "user", "other")
            elif race == "take-back":
                await rpc(h, "thread.take-back", h.desk, message_id="build", thread_id=h.thread, reason="lead_unreachable")
            elif race == "off":
                await switch(h, "off")
            elif race == "lead":
                await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
            elif race == "lost":
                await options["before_body"]()
                raise RuntimeError("possible input")
            await paste(name, text, **options)

        monkeypatch.setattr(thread_remaining, "working", lambda *args: busy)
        monkeypatch.setattr(h.tmux, "paste", staged)
        await ask(h, monkeypatch)
        assert h.inputs_at(SEAT_B) == 1
        monkeypatch.setattr(h.tmux, "paste", paste)
        await ask(h, monkeypatch)
        assert h.inputs_at(SEAT_B) == 1
        busy = False
        if race == "input":
            await native_event(h, SEAT_B, "Other answer", "assistant", "other-final")
        for _ in range(2):
            await ask(h, monkeypatch)
        again = race in ("busy", "input")
        assert h.inputs_at(SEAT_B) == 1 + again
        if again:
            await native_event(h, SEAT_B, "Finished", "assistant", "second")
        await pump(h, expire=True)
        assert await linked(client) == ["Started", *(["Finished"] if again else [])]
        assert len(await returns(h)) == int(not again)
    journey_of(tmp_path, monkeypatch, body)


def test_two_results_of_one_lead_are_asked_one_after_the_other(tmp_path, monkeypatch):
    async def body(h, client):
        await deliver(h, client, monkeypatch)
        await first(h)
        row, own = await say(h, client, "two", text="Now the return trip")
        await classify(h, row, own, {"places": [h.thread], "ongoing": True})
        await pump(h)
        await native_event(h, SEAT_B, "Also started", "assistant", "second-first")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        await ask(h, monkeypatch)
        assert h.inputs_at(SEAT_B) == 3
        await native_event(h, SEAT_B, "First result", "assistant", "result-one")
        await ask(h, monkeypatch)
        await ask(h, monkeypatch)
        assert h.inputs_at(SEAT_B) == 4
        await native_event(h, SEAT_B, "Second result", "assistant", "result-two")
        await ask(h, monkeypatch)
        assert await linked(client) == ["Started", "First result"]
        assert await linked(client, "two") == ["Also started", "Second result"]
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("take", [False, True])
def test_two_places_are_independent(tmp_path, monkeypatch, take):
    from test_assistant_composite_addressing import SENDER

    async def body(h, client):
        install_transcript(h, monkeypatch)
        leads = {h.thread: SEAT_B, await opened(h, "Second"): SENDER}
        for thread, target in leads.items():
            await rpc(h, "thread.lead.set", h.desk, thread_id=thread, stream=target)
        row, own = await say(h, client, "both", text=WORDS)
        await classify(h, row, own, {"places": list(leads), "ongoing": True})
        await pump(h)
        for target in leads.values():
            wire, = [text for name, text in h.tmux.inputs if name == target.split(":")[1]]
            assert "only your part" in wire and "agent-orch" not in wire
            await native_event(h, target, "First " + target, "assistant", "first-" + target)
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        if take:
            action = dict(message_id="both", reason="lead_unreachable")
            for invalid in ("", None, "thr-" + "0" * 32):
                with pytest.raises(ValueError, match="home_result_unavailable"):
                    await h.ledger.request("thread.take-back", {**action, "thread_id": invalid}, h.desk)
            taken = await rpc(h, "thread.take-back", h.desk, **action, thread_id=h.thread)
            assert taken["thread_id"] == h.thread and "result" in taken["text"]
        await ask(h, monkeypatch)
        assert h.inputs_at(SEAT_B) == 2 - take and h.inputs_at(SENDER) == 2
        for target in leads.values():
            await native_event(h, target, "Result " + target, "assistant", "result-" + target)
        for _ in range(2):
            await ask(h, monkeypatch)
        assert await linked(client, "both") == ["First " + t for t in leads.values()] + [
            "Result " + t for t in leads.values() if not (take and t == SEAT_B)]
        assert len(await returns(h)) == int(take)
    journey_of(tmp_path, monkeypatch, body)


def test_joint_answer_to_two_home_inputs_stays_private(tmp_path, monkeypatch):
    async def body(h, client):
        one, _ = await deliver(h, client, monkeypatch)
        two, own = await say(h, client, "update", text="Also include Tuesday")
        await classify(h, two, own, {"places": [h.thread], "ongoing": True})
        await pump(h)
        await first(h)
        await pump(h)
        for row in (one, two):
            part, = (await pending(h, row))["home_parts"]
            assert part["state"] == "returned" and part["reason"] == "unverified"
        assert not await linked(client) and not await linked(client, "update")
        assert len(await returns(h)) == 2 and not await questions(h)
        assert h.inputs_at(SEAT_B) == 2
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_a_new_planner_is_asked_in_its_own_chat(tmp_path, monkeypatch, durable, provider):
    import machines
    from test_codex_setup_opening import normalize
    from test_home_idea_chat import planner
    import test_thread_direct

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
        row, own = await say(h, client, "build", text="Prepare an itinerary")
        await classify(h, row, own, {"places": [{"new": "Travel"}], "ongoing": True})
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions WHERE input_id='build'")
        target = item["target"]
        filing, = await query(h, "SELECT happened_at FROM v2_thread_filing_state WHERE source='reply' AND subject_id=?",
                              item["send_key"])
        saved = await h.store.read_feature(lambda c: handover.read(c, h.ledger.composite_stream, "build"))
        assert saved["parts"][0]["landed_at"] == filing["happened_at"]
        await event(h, target, "Checking the dates", "assistant", "first")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        await restarted(h)
        await ask(h, monkeypatch)
        assert h.inputs_at(target) == 2
        await event(h, target, "The train leaves on Friday", "assistant", "second")
        for _ in range(2):
            await restarted(h)
            await ask(h, monkeypatch)
        assert h.inputs_at(target) == 2 and not await returns(h)
        assert await linked(client) == ["Checking the dates", "The train leaves on Friday"]
        stream = await history(client, stream_id=target)
        assert [e["text"] for e in stream if e["kind"] == "USER"][0] == "Prepare an itinerary"
        page = await client.rpc("thread_ledger.timeline", thread=item["thread_id"], full=True)
        assert page["entries"] and "agent-orch" not in json.dumps([stream, page])
        # The finished page has the first answer and the later result once each.
        await rpc(h, "thread.finish", h.desk, thread_id=item["thread_id"])
        for _ in range(2):
            await ThreadLedgerFiling(h.ledger).tick()
        page = await client.rpc("thread_ledger.timeline", thread=item["thread_id"], full=True)
        assert sorted(row["text"] for row in page["entries"] if row["subject_kind"] in ("direct_reply", "publication")) == [
            "Checking the dates", "The train leaves on Friday"]
    journey_of(tmp_path, monkeypatch, body)


def test_the_private_hint_is_hidden_and_has_no_command(tmp_path, monkeypatch):
    from message_envelopes import HOME_NAME_HINT, HOME_WAKE_HINT, has_home_hint
    from store import _private_provider_spans

    async def body(h, client):
        await deliver(h, client, monkeypatch)
        wire, = [text for name, text in h.tmux.inputs if name == SEAT_B.split(":")[1]]
        assert HOME_WAKE_HINT in wire and "agent-orch" not in wire
        assert "Write the later result only in reply to that question and not before" in wire
        shown, = [e for e in await history(client, stream_id=SEAT_B) if e["kind"] == "USER"]
        assert shown["text"] == WORDS
    journey_of(tmp_path, monkeypatch, body)
    name, note = HOME_NAME_HINT + '"A ] title".]', HOME_WAKE_HINT + "example.]"
    assert has_home_hint("User words" + name) and has_home_hint("User words" + note)
    assert {name.strip(), note.strip()} <= _private_provider_spans(["User words" + name + note])


async def spoken(h, text, identity, *, final=True, session=None, at=None):
    """One text of the lead's turn. Only the last one ends it."""
    from claude_jsonl_norm import normalize_claude_jsonl_record
    host, name = SEAT_B.split(":", 1)
    event, = normalize_claude_jsonl_record({
        "type": "assistant", "sessionId": session or "native-" + name, "uuid": identity,
        "timestamp": at or thread_tags.timestamp(),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}],
                    "stop_reason": "end_turn" if final else "tool_use"}}, host=host, session_name=name)
    await h.store.append_session_event(SEAT_B, event, identity=identity, limit=100)


@pytest.mark.parametrize("line", ["Nothing new.", "**Next update in 60 minutes.**", "That was the complete result."])
@pytest.mark.parametrize("before", [["I look first.", "The lane is requested."], []])
def test_a_fixed_line_is_no_answer_to_a_person(tmp_path, monkeypatch, line, before):
    """The words before it in the same turn are the answer. Without any the desk answers."""
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        await spoken(h, "Words of an earlier turn", "earlier")
        row, _ = await deliver(h, client, monkeypatch)
        for number, text in enumerate(before):
            await spoken(h, text, f"before-{number}", final=False)
        await spoken(h, line, "line")
        await ThreadLedgerFiling(h.ledger).tick()
        for _ in range(2):
            await pump(h)
        assert await linked(client) == before[-1:]
        part, = (await pending(h, row))["home_parts"]
        assert part["state"] == ("result_open" if before else "returned") and len(await returns(h)) == (not before)
        if before:
            await ask(h, monkeypatch)
            question, = await questions(h)
            assert json.dumps(before[-1]) in question["body"] and "Nothing you said later reached them" in question["body"]
            await answer(h, "The lane is ready", "result", time.time())
            await ask(h, monkeypatch)
            assert await linked(client) == [before[-1], "The lane is ready"]
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("real", [False, True])
@pytest.mark.parametrize("case", ["before the message", "after the line", "other transcript"])
def test_words_saved_late_from_outside_the_turn_are_no_answer(tmp_path, monkeypatch, case, real):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        now = datetime.now(timezone.utc)
        at = {"before the message": now - timedelta(seconds=1), "after the line": now + timedelta(hours=1)}.get(case)
        row, _ = await deliver(h, client, monkeypatch, ongoing=False)
        if real:
            await spoken(h, "The lane is requested.", "real", final=False)
        await spoken(h, "Words of another request", "late", final=False, at=at and thread_tags.timestamp(at),
                     session="other" if case == "other transcript" else None)
        await spoken(h, "Nothing new.", "line")
        await ThreadLedgerFiling(h.ledger).tick()
        for _ in range(2):
            await pump(h)
        assert await linked(client) == ["The lane is requested."] * real
        assert (await pending(h, row))["home_parts"][0]["state"] == ("answered" if real else "returned")
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("saved", ["in order", "late"])
def test_words_after_another_wake_are_no_answer(tmp_path, monkeypatch, saved):
    """They can belong to what woke the lead. Words before it still answer the person."""
    from test_thread_new_agent_history import WAKE

    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, _ = await deliver(h, client, monkeypatch, ongoing=False)
        if saved == "in order":
            await spoken(h, "The lane is requested.", "real", final=False)
            await native_event(h, SEAT_B, WAKE, "user", "wake")
            await spoken(h, "The helper is done.", "other", final=False)
        else:
            at = thread_tags.timestamp(datetime.now(timezone.utc) + timedelta(milliseconds=50))
            await native_event(h, SEAT_B, WAKE, "user", "wake")
            await spoken(h, "The helper is done.", "other", final=False, at=at)

            def swap(conn):
                """The wake was saved after the words about it."""
                with conn:
                    first, last = [r[0] for r in conn.execute("""SELECT event_id FROM session_event_tail
                        WHERE stream_id=? ORDER BY event_id DESC LIMIT 2""", (SEAT_B,))][::-1]
                    for old, new in ((first, -1), (last, first), (-1, last)):
                        conn.execute("UPDATE session_event_tail SET event_id=? WHERE event_id=?", (new, old))
            await h.store.submit(swap)
        await spoken(h, "Nothing new.", "line", at=thread_tags.timestamp(datetime.now(timezone.utc) + timedelta(seconds=1)))
        await ThreadLedgerFiling(h.ledger).tick()
        for _ in range(2):
            await pump(h)
        assert await linked(client) == (["The lane is requested."] if saved == "in order" else [])
    journey_of(tmp_path, monkeypatch, body)
