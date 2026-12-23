"""A Home message marked with one thread is answered by that thread's lead."""
import asyncio
import json
import time

import pytest

import thread_home_route as route
import thread_tags
from outbound_notices import OutboundNoticeQueue
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_assistant_home_protection import seat
from test_assistant_thread_origins import direction, history
from test_thread_cutover import cutoff
from test_thread_direct import prepare
from test_thread_record import enable, opened, rpc
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
STRICT = "assistant.strict_publication.enabled"


async def home(h, monkeypatch, mode="on"):
    """Protected Home, strict first replies, a live lead on an ordinary thread and the route's mode."""
    h.composite.thread_ledger, _ = await prepare(h)
    await enable(h)
    await cutoff(h)
    for name, value in ((thread_tags.PROTECTED_HOME, "on"), (thread_tags.ENFORCE, "on"),
                        (thread_tags.LEAD_MODE, "on"), (thread_tags.LEAD_PUBLISH_MODE, "reply")):
        await rpc(h, "setting.set", name=name, value=value)

    async def deliver(row):
        return {"delivery": "landed"}

    h.composite.dispatch = deliver
    monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
    h.ledger = h.composite.thread_ledger
    h.desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
    h.lead = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
    h.thread = await opened(h, "Colors")
    await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SEAT_B)
    h.mode = mode


async def switch(h, value):
    """The mode as its reviewed write leaves it. The ruling check has its own test."""
    def write(conn):
        with conn:
            conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (thread_tags.HOME_ROUTE, value))
    await h.store.submit(write)


async def say(h, client, key, text="Which blue?", **fields):
    """Send one Home message and let it land. Returns its route and the Home thread."""
    saved = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=key, message=text,
                             thread_home_v2=True, protected_home_v1=True, **fields)
    assert saved.get("receipt_id"), saved
    await h.composite._run_worker()
    row = await input_row(h, key)
    assert row["delivery_state"] == "landed", dict(row)
    return row, json.loads(row["route_json"])["home_thread_id"]


async def classify(h, row, own, mark, *, error=None, **others):
    """The desk's pass over one message, with the given mark fields."""
    async with seat(h, SEAT_A) as desk:
        result = await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"],
                            request_id="classify:" + row["dispatch_id"],
                            inputs={row["input_identity"]: {"tags": ["thread:" + own], **mark}, **others})
    if error:
        assert result.get("error_code") == error, result
    else:
        assert result.get("status") == "committed", result
    return result


def mark(*threads, answer="leads", **fields):
    return {"about_thread_ids": list(threads), "answer": answer, **fields}


async def hand_over(h, client, key="one"):
    row, own = await say(h, client, key)
    result = await classify(h, row, own, mark(h.thread))
    assert [item["message_id"] for item in result["delegated"]] == [key]
    return row


async def query(h, sql, *args):
    return await h.store.submit(lambda conn: [dict(row) for row in conn.execute(sql, args)])


async def saved(h, key):
    rows = await query(h, "SELECT * FROM v2_home_route_marks WHERE message_id=?", key)
    return rows[0] if rows else None


async def returned(h, key="one"):
    rows = await query(h, "SELECT reason FROM v2_thread_lead_returns WHERE message_id=?", key)
    return rows[0]["reason"] if rows else None


async def copies(h, key="one"):
    return await query(h, "SELECT * FROM v2_home_route_copies WHERE message_id=? ORDER BY sequence", key)


async def reply(h, state, key="one", caller=None, **fields):
    text = {"reason": "Not my subject"} if state == "returned" else {"message": "Navy."}
    return await rpc(h, "thread.reply", caller or h.lead, message_id=key, state=state, **(text | fields))


async def pending(h, row):
    async with seat(h, SEAT_A) as desk:
        return await desk("assistant.pending-replies", composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"])


async def desk_answer(h, row, error=None):
    async with seat(h, SEAT_A) as desk:
        result = await desk("assistant.publish", request_id="publish:" + row["dispatch_id"],
                            composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"],
                            reply_to_message_id=row["input_identity"], publish_kind="prose",
                            response_state="final", message="From the desk.", owes="none")
    assert (result.get("error_code") == error if error else result.get("event_id")), result


def journey_of(tmp_path, monkeypatch, body, mode="on"):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await home(h, monkeypatch)
        await switch(h, mode)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as client:
            await body(h, client)
    _run(tmp_path, journey, front_desk=True)


def test_home_message_reaches_its_lead_who_answers_in_the_chat(tmp_path, monkeypatch):
    async def body(h, client):
        row = await hand_over(h, client)
        copy, = await query(h, "SELECT body,recipient_stream_id FROM v2_outbound_notices WHERE kind='thread_delivery'")
        assert copy["recipient_stream_id"] == SEAT_B and "Which blue?" in copy["body"]
        assert "--return" in copy["body"] and "takes over at" not in copy["body"]
        await desk_answer(h, row, error="thread_lead_holds_reply")
        done = await reply(h, "final")
        await desk_answer(h, row, error="thread_lead_holds_reply")
        labels = direction(await history(client, include_thread_origins=True))
        answer = labels["publication:" + done["publication_key"]]
        assert answer["direction"] == "from" and answer["thread_id"] == h.thread
        assert answer["parent"]["message_id"] == "one"
        assert labels["one"]["thread_id"] == h.thread and labels["one"]["duty"]["state"] == "answered"
        assert (await saved(h, "one"))["outcome"] == "lead"
    journey_of(tmp_path, monkeypatch, body)
