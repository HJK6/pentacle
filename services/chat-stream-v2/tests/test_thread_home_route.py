"""A Home message marked with one thread is answered by that thread's lead."""
import json

import pytest

import thread_tags
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_assistant_home_protection import seat
from test_thread_cutover import cutoff
from test_thread_direct import prepare
from test_thread_record import enable, opened, rpc
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def home(h, monkeypatch):
    """Protected Home, strict first replies and a live lead on an ordinary thread."""
    h.composite.thread_ledger, _ = await prepare(h)
    await enable(h)
    await cutoff(h)
    for name, value in ((thread_tags.PROTECTED_HOME, "on"), (thread_tags.ENFORCE, "on"),
                        (thread_tags.LEAD_MODE, "on"), (thread_tags.LEAD_PUBLISH_MODE, "reply")):
        await rpc(h, "setting.set", name=name, value=value)

    async def deliver(route):
        return {"delivery": "landed"}

    h.composite.dispatch = deliver
    monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
    h.thread = await opened(h, "Colors")
    await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SEAT_B)


async def say(h, client, key, text="Which blue?", **fields):
    saved = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=key, message=text,
                             thread_home_v2=True, protected_home_v1=True, **fields)
    assert saved.get("receipt_id"), saved
    await h.composite._run_worker()
    route = await input_row(h, key)
    return route, json.loads(route["route_json"])["home_thread_id"]


def test_home_message_reaches_its_lead(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await home(h, monkeypatch)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as client:
            route, own = await say(h, client, "one")
            async with seat(h, SEAT_A) as desk:
                accepted = await desk(
                    "assistant.classify", composite_stream_id=COMPOSITE_CHAT, dispatch_id=route["dispatch_id"],
                    request_id="classify-one", inputs={"one": {"tags": ["thread:" + own, "thread:" + h.thread]}})
                assert accepted.get("status") == "committed", accepted
                assert [d["thread_id"] for d in accepted["delegated"]] == [h.thread]

    _run(tmp_path, journey, front_desk=True)
