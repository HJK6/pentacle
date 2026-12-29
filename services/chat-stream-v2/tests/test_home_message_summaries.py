"""A Home summary follows the delivery that carries the reply duty."""
from hashlib import sha256

import pytest

import message_summaries as summaries
from outbound_notices import OutboundNoticeQueue
from send_metadata import has_summary_request
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, SENDER
from test_message_summaries import LONG, reference_in
from test_message_summary_wire import frames
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import (
    classify, copies, correct_mark, journey_of, lead_post, mark, opened, query, reply, returned, rpc, say,
)
from test_thread_replies import setting

pytestmark = pytest.mark.usefixtures("virtual_submission_clock", "legacy_home_decisions")
REFERENCE = "one@" + COMPOSITE_CHAT


async def assign(h, client, *, direct=False, text=LONG, **fields):
    await setting(h, "message.summary.enabled", "on")
    if direct:
        await say(h, client, "one", text, reply_to_message_id=await lead_post(h), **fields)
    else:
        row, own = await say(h, client, "one", text, **fields)
        await classify(h, row, own, mark(h.thread))
    copy, = await copies(h)
    assert copy["duty"] and copy["lead_stream_id"] == SEAT_B


async def delivered(h, monkeypatch):
    copy = (await copies(h))[-1]
    stream = copy["lead_stream_id"]
    h.composite.sessions = h.sessions
    install_transcript(h, monkeypatch)
    h.sessions.apply_live(stream, working=True)
    queue = OutboundNoticeQueue(h.store, h.comms)
    queue.thread_ledger = h.ledger
    assert await queue.deliver_now(copy["notice_id"])
    name, text = h.tmux.inputs[-1]
    assert name == stream.split(":", 1)[1]
    return text


async def finished(h, stream):
    await native_event(h, stream, "Done", "assistant", "final-" + stream)
    await summaries.turn_ended(h.ledger, stream, h.gen[stream])


async def recipients(h):
    return [r["recipient_stream_id"] for r in await query(
        h, "SELECT recipient_stream_id FROM v2_outbound_notices WHERE kind=?", summaries.REMINDER)]


async def refused(h, caller):
    for action, extra in [(summaries.SHOW, {}), (summaries.SAVE, {"text": "No"}),
                          (summaries.SAVE, {"text": "No", "replace": True})]:
        with pytest.raises(ValueError, match="^message_summary_unknown"):
            await h.ledger.request(action, {"reference": REFERENCE, **extra}, caller)


async def save(h, caller):
    pushed = frames(h)
    args = {"reference": REFERENCE, "text": "Choose a color"}
    result = await h.ledger.request(summaries.SAVE, args, caller)
    assert result["changed"] and result["author_stream_id"] == caller["stream_id"]
    assert [(f["stream_id"], f["message_id"]) for f in pushed if f["type"] == summaries.FRAME] == [
        (COMPOSITE_CHAT, "one")]
    view = await h.ledger.request(summaries.SHOW, {"reference": REFERENCE}, caller)
    assert len(view["revisions"]) == 1


@pytest.mark.parametrize("mode", ["on", "observe"])
def test_home_copy_reminds_its_lead_after_the_final(tmp_path, monkeypatch, mode):
    async def body(h, client):
        await assign(h, client, direct=mode == "observe")
        text = await delivered(h, monkeypatch)
        await reply(h, "final")
        await finished(h, SEAT_A)
        await finished(h, SEAT_B)
        await summaries.turn_ended(h.ledger, SEAT_B, h.gen[SEAT_B])
        assert has_summary_request(text) and reference_in(text) == REFERENCE
        assert await recipients(h) == [SEAT_B]
        await save(h, h.lead)
    journey_of(tmp_path, monkeypatch, body, mode)


def test_only_the_holder_can_save_even_after_final(tmp_path, monkeypatch):
    async def body(h, client):
        await assign(h, client)
        await delivered(h, monkeypatch)
        await reply(h, "final")
        other = await opened(h, "Paper")
        await rpc(h, "thread.lead.set", thread_id=other, stream=SENDER)
        await refused(h, h.peer())
        await save(h, h.lead)
        await rpc(h, "thread.lead.clear", thread_id=other)
        await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SENDER)
        await refused(h, h.lead)
        await refused(h, h.peer())
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("case", ["desk", "several", "observe"])
def test_an_information_copy_has_no_summary_right_or_reminder(tmp_path, monkeypatch, case):
    async def body(h, client):
        await setting(h, "message.summary.enabled", "on")
        fields = mark(h.thread)
        if case == "desk":
            fields = mark(h.thread, answer="desk", answer_reason="operations")
        elif case == "several":
            other = await opened(h, "Paper")
            await rpc(h, "thread.lead.set", thread_id=other, stream=SENDER)
            fields = mark(other, h.thread)
        row, own = await say(h, client, "one", LONG)
        await classify(h, row, own, fields)
        items = await copies(h)
        assert len(items) == (2 if case == "several" else 1) and not any(c["duty"] for c in items)
        assert not has_summary_request(await delivered(h, monkeypatch))
        for item in items:
            stream = item["lead_stream_id"]
            await refused(h, h.lead if stream == SEAT_B else h.peer())
            await finished(h, stream)
        assert not await recipients(h)
    journey_of(tmp_path, monkeypatch, body, "observe" if case == "observe" else "on")


@pytest.mark.parametrize("case", ["wrong_mark", "same_thread", "cleared", "handback"])
def test_a_return_withdraws_access_and_both_reminders(tmp_path, monkeypatch, case):
    async def body(h, client):
        await assign(h, client)
        await delivered(h, monkeypatch)
        if case == "wrong_mark":
            await rpc(h, "thread.take-back", h.desk, message_id="one", reason="wrong_mark")
        elif case == "handback":
            await reply(h, "returned")
        else:
            change = mark(h.thread, answer="desk", answer_reason="operations") if case == "same_thread" else mark()
            assert (await correct_mark(h, change))["revision"] == 2
        assert await returned(h)
        await refused(h, h.lead)
        for stream in (SEAT_B, SEAT_A):
            await finished(h, stream)
        assert not await recipients(h)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("move", ["thread", "lead"])
def test_only_the_new_holder_can_summarize_a_moved_copy(tmp_path, monkeypatch, move):
    async def body(h, client):
        from test_voice_context import CONTEXT

        class Blobs:
            async def read_verified(self, sha, *, max_bytes):
                return b"picture"

        h.comms.blob_store = Blobs()
        h.comms.attachment_materializer.root = tmp_path / "staged"
        files = [{"key": sha256(b"picture").hexdigest(), "mime": "image/png", "bytes": 7}]
        await assign(h, client, attachments=files, meta={"voice": {"duration_s": 15, "context_v1": CONTEXT}})
        if move == "thread":
            other = await opened(h, "Paper")
            await rpc(h, "thread.lead.set", thread_id=other, stream=SENDER)
            assert (await correct_mark(h, mark(other)))["revision"] == 2
        else:
            await reply(h, "acknowledged")
            await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SENDER)
        await refused(h, h.lead)
        text = await delivered(h, monkeypatch)
        assert "<voice-context-v1>" in text and "Files:" in text
        assert ("already acknowledged" in text) == (move == "lead")
        assert has_summary_request(text) and reference_in(text) == REFERENCE
        await reply(h, "final", caller=h.peer())
        await finished(h, SENDER)
        assert await recipients(h) == [SENDER]
        await save(h, h.peer())
        await refused(h, h.lead)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("case", ["short", "off"])
def test_no_summary_request_for_an_ineligible_message(tmp_path, monkeypatch, case):
    async def body(h, client):
        if case == "short":
            await assign(h, client, text="Blue?")
        else:
            await setting(h, "message.summary.enabled", "off")
            row, own = await say(h, client, "one", LONG)
            await classify(h, row, own, mark(h.thread))
        assert not has_summary_request(await delivered(h, monkeypatch))
        await finished(h, SEAT_B)
        assert not await recipients(h)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("answered", [False, True])
def test_a_new_generation_needs_its_own_duty_delivery(tmp_path, monkeypatch, answered):
    async def body(h, client):
        from test_thread_leads import close, seat

        await assign(h, client)
        if answered:
            await reply(h, "final")
        await close(h, h.lead)
        reopened = await seat(h, SEAT_B)
        assert reopened["session_generation"] != h.lead["session_generation"]
        await refused(h, reopened)
        await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SEAT_B)
        items = await copies(h)
        if answered:
            assert len(items) == 1
            await refused(h, reopened)
        else:
            assert len(items) == 2 and items[-1]["lead_generation"] == reopened["session_generation"]
            await save(h, reopened)
    journey_of(tmp_path, monkeypatch, body)


def test_replacing_the_lead_after_final_stops_the_old_reminder(tmp_path, monkeypatch):
    async def body(h, client):
        await assign(h, client)
        await delivered(h, monkeypatch)
        await reply(h, "final")
        await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SENDER)
        for stream in (SEAT_B, SENDER, SEAT_A):
            await finished(h, stream)
        assert not await recipients(h)
    journey_of(tmp_path, monkeypatch, body)
