"""The sending chat owns the input and every answer, independently of reply duty."""
import json

import pytest

from test_advisor_rule_forward import input_row
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B
from test_assistant_thread_origins import direction, history
from test_thread_home_route import (
    check_exchange, classify, copies, correct_mark, desk_answer, journey_of, lead_post,
    mark, opened, pending, reply, rpc, saved, say, switch,
)
import thread_home_route
import thread_tags
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock", "legacy_home_decisions")


async def origins(client):
    return direction(await history(client, include_thread_origins=True))


def test_home_offer_does_not_follow_delegation(tmp_path, monkeypatch):
    async def body(h, client):
        await return_due(h.composite)
        assert h.composite.project_session({})["capabilities"].get(thread_home_route.DIRECT_REPLY) is True
        await switch(h, "on")
        await rpc(h, "setting.set", name=thread_tags.LEAD_PUBLISH_MODE, value="post")
        assert h.composite.project_session({})["capabilities"].get(thread_home_route.DIRECT_REPLY) is True
    journey_of(tmp_path, monkeypatch, body, "off")


def test_home_reply_off_has_one_link_no_copy_and_no_duty(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        parent = await lead_post(h)
        row, own = await say(h, client, "one", reply_to_message_id=parent)
        assert row["reply_to_message_id"] == parent
        assert (await pending(h, row))["pending_inputs"] == ["one"]
        assert (await origins(client))["one"]["thread_id"] == h.thread
        await classify(h, row, own, {"about_thread_ids": [h.thread]})
        assert not await copies(h) and await saved(h, "one") is None
        await desk_answer(h, row)
        await check_exchange(h, client, other, "one", "publish:" + row["dispatch_id"], SEAT_A)
        # A duplicate after eligibility changes cannot move the original into a lead chat.
        await switch(h, "on")
        again = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="one", message="Which blue?",
                                 thread_home_v2=True, protected_home_v1=True, reply_to_message_id=parent)
        assert again.get("receipt_id"), again
        assert not await copies(h)
        await check_exchange(h, client, other, "one", "publish:" + row["dispatch_id"], SEAT_A)
    journey_of(tmp_path, monkeypatch, body, "off")


def test_home_reply_keeps_its_thread_if_delegation_stops_before_landing(tmp_path, monkeypatch):
    async def body(h, client):
        parent = await lead_post(h)
        sent = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="one", message="Why?",
                                thread_home_v2=True, protected_home_v1=True, reply_to_message_id=parent)
        assert sent.get("receipt_id"), sent
        await switch(h, "off")
        await h.composite._run_worker()
        assert (await origins(client)).get("one", {}).get("thread_id") == h.thread
        assert not await copies(h) and await saved(h, "one") is None
    journey_of(tmp_path, monkeypatch, body)


async def desk_exchange(h, client):
    row, own = await say(h, client, "one")
    await classify(h, row, own, mark(h.thread, answer="desk", answer_reason="operations"))
    await desk_answer(h, row)
    return "publication:publish:" + row["dispatch_id"]


@pytest.mark.parametrize("mode", ["observe", "on"])
def test_home_answer_inherits_the_exact_input_and_can_be_answered(tmp_path, monkeypatch, mode):
    async def body(h, client):
        other = await opened(h, "Paper")
        parent = await desk_exchange(h, client)
        await check_exchange(h, client, other, "one", parent.removeprefix("publication:"), SEAT_A)
        origin = (await origins(client)).get(parent)
        assert origin and origin["direction"] == "from" and origin["thread_id"] == h.thread
        assert origin["parent"]["message_id"] == "one"
        row, _ = await say(h, client, "two", reply_to_message_id=parent)
        assert [d["message_id"] for d in (await pending(h, row))["delegated"]] == ["two"]
        assert (await correct_mark(h, {"about_thread_ids": []}))["revision"] == 2
        labels = await origins(client)
        assert parent not in labels and labels["two"]["thread_id"] == h.thread
        assert [d["message_id"] for d in (await pending(h, row))["delegated"]] == ["two"]
        done = await reply(h, "final", "two")
        await check_exchange(h, client, other, "two", done["publication_key"], SEAT_B)
    journey_of(tmp_path, monkeypatch, body, mode)


@pytest.mark.parametrize("cleared", ["input", "answer"])
def test_a_cleared_association_is_not_inherited(tmp_path, monkeypatch, cleared):
    async def body(h, client):
        parent = await desk_exchange(h, client)
        key, revision = ("one", 1) if cleared == "input" else (parent, 0)
        change = await correct_mark(h, {"about_thread_ids": []}, key, revision)
        assert change.get("revision") == revision + 1, change
        assert parent not in await origins(client)
        page = await rpc(h, "timeline", thread=h.thread, full=True)
        assert all("publication:" + e["subject_id"] != parent for e in page["entries"])
        await say(h, client, "two", reply_to_message_id=parent)
        assert await saved(h, "two") is None and not await copies(h, "two")
    journey_of(tmp_path, monkeypatch, body)


def test_combined_home_answer_requires_every_parent_and_never_quotes_one(tmp_path, monkeypatch):
    async def body(h, client):
        for key in ("one", "two"):
            sent = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=key, message="Blue?",
                                    thread_home_v2=True, protected_home_v1=True)
            assert sent.get("receipt_id"), sent
        await h.composite._run_worker()
        row = await input_row(h, "one")
        own = json.loads(row["route_json"])["home_thread_id"]
        label = {"about_thread_ids": [h.thread]}
        await classify(h, row, own, label, two={"tags": ["thread:" + own], **label})
        await desk_answer(h, row, reply_to_message_ids=["one", "two"])
        answer = "publication:publish:" + row["dispatch_id"]
        assert (await origins(client))[answer] == {"direction": "from", "thread_id": h.thread, "title": "Colors"}
        other = await opened(h, "Paper")
        assert (await correct_mark(h, {"about_thread_ids": [other]}, "two"))["revision"] == 2
        assert answer not in await origins(client)
        for thread in (h.thread, other):
            page = await rpc(h, "timeline", thread=thread, full=True)
            assert all("publication:" + e["subject_id"] != answer for e in page["entries"])
    journey_of(tmp_path, monkeypatch, body, "off")


def test_answer_after_a_wrong_mark_does_not_recover_the_withdrawn_thread(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "one")
        await classify(h, row, own, mark(h.thread))
        await rpc(h, "thread.take-back", h.desk, message_id="one", reason="wrong_mark")
        await classify(h, row, own, {}, request="returned")
        await desk_answer(h, row)
        answer = "publication:publish:" + row["dispatch_id"]
        assert answer not in await origins(client)
        page = await rpc(h, "timeline", thread=h.thread, full=True)
        assert all("publication:" + e["subject_id"] != answer for e in page["entries"])
    journey_of(tmp_path, monkeypatch, body)


def test_accepted_reply_keeps_its_destination_when_parent_changes_before_dispatch(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        parent = await desk_exchange(h, client)
        sent = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="two", message="Why?",
                                thread_home_v2=True, protected_home_v1=True, reply_to_message_id=parent)
        assert sent.get("receipt_id"), sent
        assert (await correct_mark(h, {"about_thread_ids": [other]}))["revision"] == 2
        await h.composite._run_worker()
        labels = await origins(client)
        assert labels[parent]["thread_id"] == other
        assert labels["two"]["thread_id"] == h.thread
        done = await reply(h, "final", "two")
        await check_exchange(h, client, other, "two", done["publication_key"], SEAT_B)
    journey_of(tmp_path, monkeypatch, body)
