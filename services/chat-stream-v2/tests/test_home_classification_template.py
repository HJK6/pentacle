"""A rejected Home decision can be corrected with the original key, before any work starts."""
import json
import shlex

import pytest

import home_handover
from test_home_handover import pump
from test_home_idea_chat import CODEX, home, planner, seeded_start
from test_thread_home_route import (COMPOSITE_CHAT, SEAT_A, SEAT_B, journey_of, opened, pending,
                                    query, rpc, say, seat, thread_tags)

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def submit(h, row, inputs, actor=SEAT_A, request="one attempt"):
    async with seat(h, actor) as desk:
        return await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT,
                          dispatch_id=row["dispatch_id"], request_id=request, inputs=inputs)


async def untouched(h):
    for table in ("assistant_classification_passes", "home_route_marks", "assistant_thread_links",
                  "home_discussions"):
        assert not await query(h, "SELECT 1 FROM v2_" + table)
    assert not h.inputs_at(SEAT_B)


def test_rejected_sequence_then_one_new_chat(tmp_path, monkeypatch):
    async def body(h, client):
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=thread_tags.PLANNER, value=CODEX)
        pane = planner(h, tmp_path, monkeypatch)
        text = "  Take stock of the demo library.\nKeep $(example) literal.  "
        row, own = await say(h, client, "stock", text=text)
        tag = "thread:" + own
        async def reject(code, **choice):
            reply = await submit(h, row, {"stock": choice})
            assert reply["error_code"] == code
            await untouched(h)
            assert pane.created == 0
            assert reply["classification_instructions"] == home_handover.INSTRUCTIONS
            assert reply["classification_template"] == {"stock": {"places": None}}
            assert reply["classification_example"] == {"stock": {"places": [{"new": "Title"}], "ongoing": True}}
            assert "stock" in reply["error"] and tag not in reply["error"]
            assert "example)" not in json.dumps(reply)
            assert shlex.split(reply["classify_command"])[-4:] == ["--request-id", "one attempt", "--inputs-json", "-"]
            return reply
        await reject("home_places_required")
        await reject("home_discussion_open_thread_required", places=[own])
        manual = await opened(h, "Demo library stocktake")
        await reject("home_places_invalid", tags=[tag, "general_question"], places=[])
        await reject("home_places_invalid", places=[manual[:8]])
        retry = await reject("home_discussion_lead_required", places=[manual], ongoing=True)
        decision = retry["classification_example"]
        decision["stock"]["places"][0]["new"] = "Library stocktake"
        assert (await submit(h, row, decision))["status"] == "committed"
        await pump(h)
        assert (await submit(h, row, decision))["status"] == "replayed"
        decision["stock"]["places"][0]["new"] = "Different"
        conflict = await submit(h, row, decision)
        assert conflict["error_code"] == "assistant_classify_conflict" and "classification_template" not in conflict
        await pump(h)
        item, = await query(h, "SELECT target,thread_id FROM v2_home_discussions")
        assert item["thread_id"] != manual and h.inputs_at(item["target"]) == pane.created == 1
        source, = [e for e in await h.store.fetch_session_event_tail(item["target"], limit=10) if e["kind"] == "USER"]
        assert source["text"] == text
    journey_of(tmp_path, monkeypatch, body)


def test_pending_unedited_and_partial_decisions(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "work")
        await say(h, client, "hello", text="Hello")
        view = await pending(h, row)
        inputs = view["classification_template"]
        assert inputs == {key: {"places": None} for key in ("work", "hello")}
        blind = await submit(h, row, inputs)
        assert blind["error_code"] == "home_places_invalid" and blind["classification_template"] == inputs
        await untouched(h)
        inputs["work"] = {"places": [h.thread], "ongoing": True}
        reply = await submit(h, row, inputs)
        assert reply["classification_template"] == inputs
        await untouched(h)
        inputs["hello"]["places"] = []
        assert (await submit(h, row, inputs))["pass"]["members"] == ["hello"]
        await pump(h)
        assert h.inputs_at(SEAT_B) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_manual_chat_rejects_entire_batch_without_dispatch(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "a")
        await say(h, client, "b")
        manual = await opened(h, "Library")
        choices = {"a": {"places": [{"new": "Colors"}]}, "b": {"places": [manual]}}
        refused = await submit(h, row, choices)
        assert refused.get("error_code") == "home_discussion_lead_required", refused
        await untouched(h)
        assert refused["classification_template"]["a"] == choices["a"]
        assert refused["classification_template"]["b"]["places"] is None
    journey_of(tmp_path, monkeypatch, body)


def test_wrong_owner_gets_no_retry(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "private")
        reply = await submit(h, row, {"private": {"tags": ["idea"]}}, actor=SEAT_B)
        assert reply.get("error_code") and "classification_template" not in reply
        assert own not in json.dumps(reply)
    journey_of(tmp_path, monkeypatch, body)


def test_explicit_off_still_opens_legacy_discussion(tmp_path, monkeypatch):
    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        view = await desk("assistant.pending-replies", dispatch_id=dispatch, composite_stream_id=COMPOSITE_CHAT)
        assert "classification_template" not in view and view["home_decisions_required"] == ["m0"]
        open_one = await seeded_start(h, dispatch, classify, publish)
        target = (await open_one("original"))["chat"]["stream_id"]
        assert pane.created == h.inputs_at(target) == 1
    home(tmp_path, monkeypatch, journey)


def test_the_dispatch_leaves_the_decision_form_to_the_lookup(tmp_path, monkeypatch):
    async def body(h, client):
        row, _ = await say(h, client, "one")
        text = json.loads(row["route_json"])["direct_envelope"]["wire_body"]
        assert "Follow classification_instructions" in text and "required_thread_tags" not in text
    journey_of(tmp_path, monkeypatch, body)


def test_the_service_files_the_home_tag_and_keeps_earlier_tags(tmp_path, monkeypatch):
    """Both blind tests failed on a tag that the desk added. It now names the place only."""
    async def body(h, client):
        from test_home_handover import desk_answer

        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "work")
        hello, _ = await say(h, client, "hello", text="Hello")

        def mark(conn):
            with conn:
                entry = thread_tags.operator_entry(conn.execute(
                    "SELECT * FROM v2_assistant_composite_routes WHERE input_identity='work'").fetchone())
                thread_tags.add_tags(conn, entry, [("issue", "")], origin="classify")
        await h.store.submit(mark)
        view = await pending(h, row)
        assert not any(word in view["classification_instructions"] for word in
                       ("required_thread_tags", "issue", "idea ", "management", "goal", "lane", "inline"))
        inputs = {"work": {"places": [h.thread], "ongoing": True}, "hello": {"places": [], "ongoing": False}}
        saved = await submit(h, row, inputs)
        assert saved["status"] == "committed" and saved["pass"]["classification"] == {
            "hello": {"places": [], "tags": ["thread:" + own]}}
        for again in (inputs, {**inputs, "hello": {"places": []}}):
            replay = await submit(h, row, again)
            assert replay["status"] == "replayed" and replay["receipt"] == saved["receipt"]

        async def tags(key):
            return await h.store.read_feature(
                lambda c: sorted(thread_tags.live_tags(c, ("operator_message", COMPOSITE_CHAT, key))))
        assert await tags("work") == [("issue", ""), ("thread", own)] and await tags("hello") == [("thread", own)]
        part, = (await pending(h, row))["home_parts"]
        assert part["state"] == "queued" and part["tags"] == ["issue", "thread:" + own]
        await desk_answer(h, hello)
        await pump(h, expire=True)
        view = await pending(h, row)
        assert view["classification_template"] == {"work": {}}
        refused = await submit(h, row, {"work": {"places": []}}, request="returned")
        assert refused["error_code"] == "home_places_conflict" and refused["classification_template"] == {"work": {}}
        reply = await submit(h, row, {"work": {}}, request="returned")
        assert reply["status"] == "committed", reply
        assert await tags("work") == [("issue", ""), ("thread", own)]
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body)
