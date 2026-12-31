"""Two messages with the same words keep their own IDs, also when the first is read in a later second than it was written."""
import asyncio
import json
import time

import pytest

from test_home_handover import pump
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import SEAT_B, classify, journey_of, query, rpc, say

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
KEYS = ("first", "second")


def read_late(h, monkeypatch):
    """The provider writes the text. The service reads it after the clock has moved to the next second."""
    install_transcript(h, monkeypatch)
    stamp = h.store.stamp_event_with_send_receipt

    async def late(event, **options):
        if event["kind"] == "USER":
            await asyncio.to_thread(time.sleep, 1.01 - time.time() % 1)
        return await stamp(event, **options)
    monkeypatch.setattr(h.store, "stamp_event_with_send_receipt", late)


async def owners(h):
    """The receipt that each text got, and the receipts of the messages in the order they were sent."""
    events = [e for e in await h.store.fetch_session_event_tail(SEAT_B, limit=20) if e["kind"] == "USER"]
    assert [e["text"] for e in events] == ["Yes please."] * 2 and h.inputs_at(SEAT_B) == 2
    sent = await query(h, f"SELECT request_id,receipt_id FROM v2_send_receipts WHERE to_stream_id='{SEAT_B}' "
                          "GROUP BY request_id,receipt_id ORDER BY min(rowid)")
    return [(e["request_id"], e["receipt_id"]) for e in events], [(row["request_id"], row["receipt_id"]) for row in sent]


@pytest.mark.parametrize("answered", [False, True])
def test_same_words_sent_directly(tmp_path, monkeypatch, answered):
    async def body(h, client):
        read_late(h, monkeypatch)
        saved = []
        for key in KEYS:
            saved.append((await client.rpc("send", stream_id=SEAT_B, msg_id=key, message="Yes please."))["receipt_id"])
            if answered:
                await native_event(h, SEAT_B, "Answer to " + key, "assistant", "answer-" + key)
        got, sent = await owners(h)
        assert got == sent and [receipt for _, receipt in got] == saved and saved[0] != saved[1]
    journey_of(tmp_path, monkeypatch, body)


def test_same_words_handed_to_a_thread(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        read_late(h, monkeypatch)
        for key in KEYS:
            row, own = await say(h, client, key, text="Yes please.")
            await classify(h, row, own, {"places": [h.thread]})
            await pump(h)
            await native_event(h, SEAT_B, "Answer to " + key, "assistant", "answer-" + key)
            await pump(h)
        got, sent = await owners(h)
        assert got == sent and got[0] != got[1]
        parts = {r["message_id"]: json.loads(r["handover_json"])["parts"][0]["state"]
                 for r in await query(h, "SELECT message_id,handover_json FROM v2_home_route_marks")}
        assert parts == dict.fromkeys(KEYS, "landed")
    journey_of(tmp_path, monkeypatch, body)
