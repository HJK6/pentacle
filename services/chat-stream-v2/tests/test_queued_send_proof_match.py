"""A queued peer send proves from its queued-command event, stamped or not (S2 (c))."""

import pytest

from claude_jsonl_norm import normalize_claude_jsonl_records
from comms import Comms
from store import Store


HOST = "fixture"
NAME = "queued"
STREAM = f"{HOST}:{NAME}"
BIRTH = "2026-11-29T08:00:00Z"
REQUEST = "send-0f0e0d0c-0b0a-4908-8706-050403020100"
BODY = "queued payload"
WIRE = f"[from fixture:sender] [send:{REQUEST}]\n{BODY}"


@pytest.fixture
def store():
    store = Store(":memory:")
    store.start()
    yield store
    store.stop()


def queued_event(prompt: str = WIRE) -> dict:
    """The event ingest builds from Claude's queued_command attachment record."""
    [event] = normalize_claude_jsonl_records(
        [{"type": "attachment", "timestamp": BIRTH, "uuid": "queued-record",
          "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": prompt}}],
        host=HOST, session_name=NAME,
    )
    assert event["kind"] == "USER" and event["raw"]["subtype"] == "queued-command"
    return {**event, "stream_id": STREAM}


async def live_receipt(store) -> None:
    await store.open_session(HOST, NAME, provider="claude", created_at=BIRTH, pane_pid="123")
    await store.append_send_receipt(
        to_stream_id=STREAM, request_id=REQUEST, receipt_id="receipt-queued",
        state="accepted", wire_text=WIRE, display_text=BODY, attachments=[],
        delivery="accepted", submission_confirmed=False,
    )


@pytest.mark.asyncio
async def test_queued_event_through_ingest_stamping_proves_the_send(store):
    await live_receipt(store)
    # The receipt digests the stripped wire (store.py append_send_receipt), so
    # the enveloped queued text is left unstamped: the shape seen live.
    event = await store.stamp_event_with_send_receipt(queued_event())
    assert event["text"] == WIRE and "provider_text_digest" not in event
    assert Comms._tail_event_matches_submission(event, STREAM, WIRE) is True


def test_digest_of_the_enveloped_wire_proves_the_send():
    from submission_events import provider_text_digest
    event = {"kind": "USER", "stream_id": STREAM, "text": BODY,
             "provider_text_digest": provider_text_digest(WIRE), "raw": {}}
    assert Comms._tail_event_matches_submission(event, STREAM, WIRE) is True


@pytest.mark.asyncio
async def test_unstamped_queued_event_proves_the_send(store):
    await live_receipt(store)
    event = queued_event()
    assert event["text"] == WIRE and "provider_text_digest" not in event
    assert Comms._tail_event_matches_submission(event, STREAM, WIRE) is True


@pytest.mark.asyncio
async def test_queued_event_for_other_text_does_not_prove(store):
    await live_receipt(store)
    other = f"[from fixture:sender] [send:{REQUEST}]\nsomething else"
    for event in (queued_event(other), await store.stamp_event_with_send_receipt(queued_event(other))):
        assert Comms._tail_event_matches_submission(event, STREAM, WIRE) is False


def test_plain_user_event_with_the_envelope_still_does_not_prove():
    event = {"kind": "USER", "stream_id": STREAM, "text": WIRE, "raw": {}}
    assert Comms._tail_event_matches_submission(event, STREAM, WIRE) is False
