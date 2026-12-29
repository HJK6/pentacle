"""Two threads are combined and separated again: who decides, who works on each open item and what a reader sees.

test_each_state_on_an_operators_device also writes the frames of the journey when COMBINE_RECORDING names a new folder.
"""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from sessions import VerbError
from smoke.test_connection_logging_socket import _connection
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_send_semantics import HOST
from test_thread_answer import ANSWER, READ, seat
from test_thread_assets import ask, enable as enable_assets, publish, services
from test_thread_direct import OPERATOR, close_lead, install_transcript, prepare
from test_thread_record import APPEND, PENDING, enable, opened, rpc, show
from test_thread_report_feedback import partial, start
from test_thread_start import clients
import thread_leads
import thread_registry
import thread_tags as tags
import thread_work

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
A, B, C = ("thr-" + letter * 32 for letter in "abc")
ONE, TWO, THREE = SENDER, SEAT_B, HOST + ":seat-c"
TITLES = {A: "Paper for the cards", B: "Printing the cards"}
WORDS = {"a-1": "Which paper is thicker?", "a-2": "Please order a sample sheet.", "b-1": "How many cards fit on a sheet?",
         "b-2": "Print two extra sheets.", "b-3": "Cut the corners round.", "c-1": "Who folds the cards?"}
ANSWERS = {"a-1": "The matte paper is thicker.", "b-1": "Eight cards fit on a sheet.", "b-2": "Two extra sheets are planned."}
QUESTION, REPORT = "Should the back be blue?", "Paper compared"


@asynccontextmanager
async def pair(h, tmp_path, monkeypatch):
    """A with agent one and B with agent two, under fixed IDs."""
    ids = iter("abcdef0123456789")
    monkeypatch.setattr(thread_registry, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(ids) * 32)))
    # This journey deliberately merges unfinished work and then splits it again.
    await h.store.put(tags.CLOSE_CHECK, "off")
    await prepare(h)
    install_transcript(h, monkeypatch)
    h.composite.thread_ledger = h.ledger
    h.composite.broadcast = h.server.broadcast
    h.ledger.questions_path = str(tmp_path / "notifications.db")
    h.decisions = []
    await enable_assets(h, "on")
    await enable(h)
    async with services(h, tmp_path) as (h.notify, h.assets):
        h.notify._broadcast = h.assets._broadcast = h.server.broadcast
        h.server.handlers.update({**h.notify.wire_handlers(), **h.assets.wire_handlers()})
        for thread, stream in ((A, ONE), (B, TWO)):
            assert await opened(h, TITLES[thread]) == thread
            await assign(h, thread, stream)
        yield


async def join(h, stream):
    """An agent starts, also again under its earlier name."""
    row = await h.sessions.open(*stream.split(":", 1), provider="claude", pane_status="pane_alive")
    h.gen[stream] = row["session_generation"]
    await h.sessions.refresh()


async def acting_agent(h, action, **fields):
    result = await rpc(h, action, seat(h, SEAT_A), **fields)
    h.decisions.append({"at": tags.timestamp(), "by": SEAT_A, "request": {"type": action, **fields}, "reply": result})
    return result


async def assign(h, thread, stream):
    """The operator sets the agent. When the acting agent does it, the agent's own chat also joins the thread."""
    fields = dict(thread_id=thread, stream=stream)
    result = await rpc(h, "thread.lead.set", **fields)
    h.decisions.append({"at": tags.timestamp(), "by": "operator", "request": {"type": "thread.lead.set", **fields}, "reply": result})


async def write(h, thread, key):
    return await rpc(h, APPEND, thread_id=thread, request_id=key, input=WORDS[key])


async def reference(h, thread, key):
    """The assignment that an agent's notice about this request names."""
    found = await h.store.read_feature(lambda conn: thread_leads.current_assignment(conn, thread, key))
    return found and dict(thread_id=thread, original_request_id=key, assignment_sequence=found["assignment_sequence"])


async def reply(h, thread, key, stream, ref=None, dispatch=None):
    auth, ref = seat(h, stream), ref or await reference(h, thread, key)
    dispatch = dispatch or (await rpc(h, READ, auth, request_id="read-" + key, **ref))["dispatch_id"]
    result = await rpc(h, ANSWER, auth, request_id="answer-" + key, **ref, dispatch_id=dispatch, state="final",
                       message=ANSWERS.get(key, "Done."))
    h.decisions.append({"at": tags.timestamp(), "by": stream, "request": {"type": ANSWER, "thread_id": thread,
                        "original_request_id": key, "message": ANSWERS.get(key, "Done.")}, "reply": result})
    return result


async def plan(h, action="thread.merge", **owners):
    """The complete decision as the preview allows it now, with these items on another side."""
    result = await rpc(h, action + ".preview", seat(h, SEAT_A), thread_id=A, survivor_id=B)
    fields = dict(thread_id=A, survivor_id=B, request_id=action, reason="Same cards",
                  expected_revision=result["expected_revision"], expected_survivor_revision=result["expected_survivor_revision"])
    if action != "thread.merge":
        fields["work_tags"] = [dict(item, thread_id=owners.get(item["work_id"].split(":")[-1], item["thread_id"]))
                               for item in result["work_tags"]]
    return fields


async def combine(h):
    return await acting_agent(h, "thread.merge", **await plan(h))


async def undo(h, **owners):
    return await acting_agent(h, "thread.merge.undo", **await plan(h, "thread.merge.undo", **owners))


async def merged_into(h):
    return [(await show(h, thread))["merged_into"] for thread in (A, B)]


async def owners(h):
    """Each open item with every thread that holds it."""
    found = {}
    for thread in sorted({(await show(h, identity))["canonical_thread_id"] for identity in (A, B)}):
        for row in (await rpc(h, PENDING, thread_id=thread, request_id="open-work"))["pending"]:
            found.setdefault(row["request_id"], []).append(thread)
    return found


async def specialists(h, question="q-colour"):
    """The question and the report with their thread and agent."""
    card = await h.notify.prompt({"type": "prompt.status", "question_id": question, "_auth_context": OPERATOR})
    report = await h.assets.asset({"type": "asset.get", "stream_id": ONE, "asset_id": "findings", "_auth_context": OPERATOR})
    return [(item["current_thread_id"], item["handler"] and item["handler"]["stream_id"])
            for item in (card["question"], report["asset"])]


async def page(h, thread):
    """What was said in a thread, oldest first, without the events of the thread itself."""
    rows = (await rpc(h, "timeline", thread=thread, full=True))["entries"]
    return [row["text"] for row in reversed(rows) if row["subject_kind"] in ("operator_message", "publication")]


async def events(h, thread, *details):
    rows = (await rpc(h, "timeline", thread=thread, full=True))["entries"]
    return [row["detail"] for row in reversed(rows) if row["subject_kind"] == "thread_event" and row["detail"] in details]


async def prepare_specialists(h):
    frame = ask(h, A, "q-colour")
    frame["envelope"].update(title="Back of the cards", body=QUESTION)
    asked = await h.notify.prompt(frame)
    assert asked["type"] == "prompt.ask.ok", asked
    published = await h.assets.asset(dict(publish(h, A), title=REPORT))
    assert published["type"] == "asset.publish.ok", published


def journey(tmp_path, monkeypatch, body):
    monkeypatch.chdir(tmp_path)

    async def run(h):
        async with pair(h, tmp_path, monkeypatch):
            await body(h)
    _run(tmp_path, run, front_desk=True)


def test_each_open_item_has_one_thread_and_only_acting_agent_or_the_operator_decides(tmp_path, monkeypatch):
    async def body(h):
        await prepare_specialists(h)
        for thread, key in ((A, "a-1"), (A, "a-2"), (B, "b-1")):
            await write(h, thread, key)
        await reply(h, A, "a-1", ONE)
        former = seat(h, TWO)
        await close_lead(h, {"stream_id": TWO, "generation": h.gen[TWO]})
        await join(h, TWO)
        others = [seat(h, ONE), former, seat(h, TWO)]

        async def refuse(action):
            decision, before = await plan(h, action), await merged_into(h)
            for auth in others:
                for verb, fields in ((action + ".preview", dict(thread_id=A, survivor_id=B)), (action, decision)):
                    with pytest.raises(VerbError, match="unauthorized"):
                        await rpc(h, verb, auth, **fields)
            assert await merged_into(h) == before

        assert await owners(h) == {"a-2": [A], "b-1": [B]}
        assert await specialists(h) == [(A, ONE)] * 2
        await refuse("thread.merge")
        await combine(h)
        await assign(h, B, TWO)
        await write(h, B, "b-2")
        assert await owners(h) == {"a-2": [B], "b-1": [B], "b-2": [B]}
        assert await specialists(h) == [(B, TWO)] * 2
        await refuse("thread.merge.undo")
        await rpc(h, "thread.merge.undo", **await plan(h, "thread.merge.undo", **{"a-2": B, "b-1": A}))
        assert await owners(h) == {"a-2": [B], "b-1": [A], "b-2": [B]}
        assert await specialists(h) == [(A, None)] * 2
        # The words stay where they were written, and so do the events of the thread.
        assert set(await page(h, A)) == {WORDS["a-1"], ANSWERS["a-1"], WORDS["a-2"]}
        assert set(await page(h, B)) == {WORDS["b-1"], WORDS["b-2"]}
        moves = "merged", "merge_undo_open"
        assert await events(h, A, *moves) == list(moves) and not await events(h, B, *moves)
    journey(tmp_path, monkeypatch, body)


def test_home_messages_return_to_their_own_thread(tmp_path, monkeypatch):
    from test_thread_home_exchanges import ANSWER as DESK, ask as say, asked, merge, page as home_page
    from test_thread_home_route import desk_answer, journey_of

    async def body(h, client):
        other = await opened(h, "Paper")
        for key, thread in (("one", other), ("two", h.thread)):
            await desk_answer(h, await say(h, client, key, thread))
        await merge(h, other, h.thread)
        await desk_answer(h, await say(h, client, "later", h.thread))
        assert await home_page(h) == [asked("one"), DESK, asked("two"), DESK, asked("later"), DESK]
        preview = await rpc(h, "thread.merge.undo.preview", thread_id=other, survivor_id=h.thread)
        await rpc(h, "thread.merge.undo", request_id="undo", reason="Separate topics",
                  **{key: preview[key] for key in ("thread_id", "survivor_id", "work_tags", "expected_revision",
                                                   "expected_survivor_revision")})
        assert await home_page(h, other) == [asked("one"), DESK]
        assert await home_page(h) == [asked("two"), DESK, asked("later"), DESK]
    journey_of(tmp_path, monkeypatch, body, "off")


@pytest.mark.parametrize("answer_first", [True, False])
@pytest.mark.parametrize("action", ["merge", "undo"])
def test_a_final_answer_counts_once_on_either_side_of_the_decision(tmp_path, monkeypatch, action, answer_first):
    async def body(h):
        await write(h, A, "a-2")
        decide = combine
        if action == "undo":
            await combine(h)
            decide = undo
        before = TWO if action == "undo" else ONE
        old = await reference(h, A, "a-2")
        dispatch = (await rpc(h, READ, seat(h, before), request_id="read", **old))["dispatch_id"]
        if answer_first:
            done = await reply(h, A, "a-2", before, old, dispatch)
            await decide(h)
            assert not await owners(h)
        else:
            await decide(h)
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await reply(h, A, "a-2", before, old, dispatch)
            assert await owners(h) == {"a-2": [B if action == "merge" else A]}
            if action == "undo":
                # Nobody is assigned until the acting agent decides.
                assert await reference(h, A, "a-2") is None
                await assign(h, A, ONE)
            after = TWO if action == "merge" else ONE
            done = await reply(h, A, "a-2", after)
            assert (await reply(h, A, "a-2", after, dispatch=dispatch))["duplicate"]
        assert done["state"] == "answered" and not await owners(h)
        assert await page(h, A) == [WORDS["a-2"], "Done."]
        assert await page(h, B) == ([WORDS["a-2"], "Done."] if action == "merge" else [])
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("when", ["before_merge", "before_undo", "after_undo"])
def test_an_answer_and_feedback_reach_the_agent_of_that_moment_once(tmp_path, monkeypatch, when):
    async def body(h):
        await start(h, A, h.notify, h.assets, monkeypatch)
        asked = await h.notify.prompt(ask(h, A))
        assert asked["type"] == "prompt.ask.ok", asked

        async def decide():
            result = await h.notify.prompt({"type": "prompt.answer", "question_id": "q-public", "selections": ["yes"],
                                            "_auth_context": OPERATOR})
            assert result["type"] == "prompt.answer.ok", result
            await partial(h.assets)

        async def deliver():
            await h.queue.drain_once(force=True)
            await h.assets.recover_submits()
            await h.notify.recover_once()
            await h.queue.drain_once(force=True)
            return [h.inputs_at(stream) for stream in (ONE, TWO)]

        if when == "before_merge":
            await decide()
        await combine(h)
        if when == "before_merge":
            assert await deliver() == await deliver() == [0, 2]
            return
        if when == "before_undo":
            await decide()
        await undo(h)
        if when == "after_undo":
            await decide()
        # A has no agent, so both wait. The earlier agents get nothing.
        assert await specialists(h, "q-public") == [(A, None)] * 2
        assert await deliver() == [0, 0]
        await assign(h, A, ONE)
        assert await deliver() == await deliver() == [2, 0]
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("lead_first", [True, False])
@pytest.mark.parametrize("action", ["thread.merge", "thread.merge.undo"])
def test_a_change_of_the_agent_and_the_decision_keep_their_order(tmp_path, monkeypatch, action, lead_first):
    async def body(h):
        await join(h, THREE)
        await write(h, A, "a-2")
        if action == "thread.merge.undo":
            await combine(h)
        ready, before = await plan(h, action, **{"a-2": B}), await merged_into(h)
        if lead_first:
            await acting_agent(h, "thread.lead.set", thread_id=B, stream=THREE)
            with pytest.raises(VerbError, match="thread_revision_conflict"):
                await acting_agent(h, action, **ready)
            assert await merged_into(h) == before
            ready = await plan(h, action, **{"a-2": B})
        await acting_agent(h, action, **ready)
        if action == "thread.merge":
            with pytest.raises(VerbError, match="thread_merged"):
                await acting_agent(h, "thread.lead.set", thread_id=A, stream=ONE)
        earlier = await reference(h, A, "a-2")
        if not lead_first:
            await acting_agent(h, "thread.lead.set", thread_id=B, stream=THREE)
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await rpc(h, READ, seat(h, TWO), request_id="late", **earlier)
        assert await owners(h) == {"a-2": [B]}
        assert (await show(h, B))["lead"]["stream_id"] == THREE
        assert (await reply(h, A, "a-2", THREE))["state"] == "answered"
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("separated", [False, True])
def test_an_agent_that_returns_answers_only_after_a_new_assignment(tmp_path, monkeypatch, separated):
    async def body(h):
        await write(h, A, "a-2")
        await combine(h)
        if separated:
            await undo(h, **{"a-2": B})
        ref = await reference(h, A, "a-2")
        dispatch = (await rpc(h, READ, seat(h, TWO), request_id="read", **ref))["dispatch_id"]
        old = {stream: seat(h, stream) for stream in (ONE, TWO)}
        for stream in (ONE, TWO):
            await close_lead(h, {"stream_id": stream, "generation": h.gen[stream]})
            await join(h, stream)
            assert h.gen[stream] != old[stream]["session_generation"]
            for auth in (old[stream], seat(h, stream)):
                with pytest.raises(VerbError, match="unauthorized|unverified"):
                    await rpc(h, ANSWER, auth, request_id="late", **ref, dispatch_id=dispatch, state="final", message="Late.")
        assert await owners(h) == {"a-2": [B]}
        await assign(h, B, TWO)
        await reply(h, A, "a-2", TWO)
        assert not await owners(h) and "Late." not in await page(h, A)
    journey(tmp_path, monkeypatch, body)


def test_the_lane_keeps_its_thread_and_its_agent(tmp_path, monkeypatch):
    from test_thread_lane_continuity import mapped
    monkeypatch.chdir(tmp_path)

    async def body(h):
        lane, _ = await mapped(h)
        other, desk = await opened(h, "Paper"), seat(h, SEAT_A)
        await rpc(h, "thread.lead.set", desk, thread_id=other, stream=SENDER)
        await rpc(h, APPEND, thread_id=other, request_id="first", input="Order paper.")

        async def leader():
            row = (await h.store.get_work_lane(lane))["lane"]
            return row["accountable_thread_id"], row["executor"], (await show(h, h.thread))["lead"]

        before = await leader()
        assert before[1] == before[2] == {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
        for action in ("thread.merge", "thread.merge.undo"):
            preview = await rpc(h, action + ".preview", desk, thread_id=other, survivor_id=h.thread)
            await rpc(h, action, desk, request_id=action, reason="Same work", **{key: preview[key] for key in (
                "thread_id", "survivor_id", "expected_revision", "expected_survivor_revision", "work_tags") if key in preview})
            assert await leader() == before
    _run(tmp_path, body, front_desk=True)


def test_a_lost_reply_and_its_repeat_have_one_effect(tmp_path, monkeypatch):
    async def body(h):
        await write(h, A, "a-2")

        async def lose(decision, action):
            async def lost(rows=None, *, thread_id=None, list_only=False):
                assert list_only is False
                raise ConnectionError("The reply is lost")
            with monkeypatch.context() as patch:
                patch.setattr(h.ledger, "_notify_origins", lost)
                with pytest.raises(ConnectionError):
                    await acting_agent(h, action, **decision)
            shown = await show(h, A)
            assert (await acting_agent(h, action, **decision))["revision"] == shown["revision"] == (await show(h, A))["revision"]
            with pytest.raises(VerbError, match="thread_request_conflict"):
                await acting_agent(h, action, **dict(decision, reason="Another reason"))

        await lose(await plan(h), "thread.merge")
        # The message itself was saved before, and its repeat finds the same record.
        assert (await write(h, A, "a-2"))["state"] == "saved"
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, APPEND, thread_id=A, request_id="a-2", input="Other words.")
        with pytest.raises(VerbError, match="thread_transition_invalid"):
            await write(h, A, "a-1")
        assert await owners(h) == {"a-2": [B]} and await page(h, B) == [WORDS["a-2"]]
        await lose(await plan(h, "thread.merge.undo"), "thread.merge.undo")
        assert await events(h, A, "merged", "merge_undo_open") == ["merged", "merge_undo_open"]
        assert await owners(h) == {"a-2": [A]} and await page(h, A) == [WORDS["a-2"]]
    journey(tmp_path, monkeypatch, body)


async def end_access(h, thread):
    """The thread now belongs to another person."""
    def change(conn):
        with conn:
            conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                         (thread, "restricted", "operator:other", "fixture", "{}"))
    await h.store.submit(change)


@pytest.mark.parametrize("separated", [False, True])
def test_a_reader_whose_access_ended_sees_and_changes_nothing(tmp_path, monkeypatch, separated):
    async def body(h):
        await prepare_specialists(h)
        for key in ("a-1", "a-2"):
            await write(h, A, key)
        await reply(h, A, "a-1", ONE)
        await combine(h)
        if separated:
            await undo(h)
        action = "thread.merge" if separated else "thread.merge.undo"
        ready = dict(await plan(h, action), request_id="late")
        await end_access(h, A)
        before = await h.store.read_feature(lambda conn: [thread_registry.canonical_thread_id(conn, key) for key in (A, B)])
        seen = []
        for auth in (OPERATOR, seat(h, SEAT_A), seat(h, ONE), seat(h, TWO)):
            for thread in (A, B):
                for verb, fields in (("thread.show", dict(thread_id=thread, include_context=True, append_protocol="composite_v2")),
                                     ("timeline", dict(thread=thread, full=True)),
                                     ("thread.status", dict(thread_id=thread)),
                                     (PENDING, dict(thread_id=thread, request_id="open"))):
                    try:
                        seen.append((auth.get("stream_id"), verb, thread, await rpc(h, verb, auth, **fields)))
                    except VerbError:
                        pass
            for view in ({}, {"overview": True, "include_context": True}, {"overview": True, "include_context": True,
                                                                          "view": "open_attention"}):
                try:
                    seen.append((auth.get("stream_id"), "thread.list", view, await rpc(h, "thread.list", auth, **view)))
                except VerbError:
                    pass
            for request in ({"type": "prompt.status", "question_id": "q-colour"}, {"type": "prompt.list"}):
                seen.append((auth.get("stream_id"), request["type"], await h.notify.prompt(dict(request, _auth_context=auth))))
            seen.append((auth.get("stream_id"), "asset.get", await h.assets.asset(
                {"type": "asset.get", "stream_id": ONE, "asset_id": "findings", "_auth_context": auth})))
            for verb, fields in ((action, ready), (action + ".preview", dict(thread_id=A, survivor_id=B)),
                                 (APPEND, dict(thread_id=A, request_id="b-3", input="More.")),
                                 ("thread.rename", dict(thread_id=A, title="Mine"))):
                with pytest.raises(VerbError):
                    await rpc(h, verb, auth, **fields)
        secrets = [TITLES[A], WORDS["a-1"], WORDS["a-2"], ANSWERS["a-1"], QUESTION, REPORT]
        leaks = [(*where, word) for *where, result in seen for word in secrets if word in json.dumps(result)]
        assert not leaks
        assert before == await h.store.read_feature(
            lambda conn: [thread_registry.canonical_thread_id(conn, key) for key in (A, B)])
    journey(tmp_path, monkeypatch, body)


CAPABILITIES = ("assistant_composite_v1", "assistant_input_results_v1", "work_lanes_v1", "work_lane_updates_v1",
                "consent_enrollment_offer_v1", "consent_open_v1", "status_log_v1")
LEDGER = "thread_ledger."


class Device:
    """An operator's phone on a real socket. Keeps every frame in the order in which it left or arrived."""

    def __init__(self, wire, credential):
        self.wire, self.credential, self.lines = wire, credential, []
        self.waiting, self.lost, self.count, self.last = {}, set(), 0, 0

    def keep(self, direction, frame, **more):
        self.last += 1
        self.lines.append({"seq": self.last, "at": tags.timestamp(), "dir": direction, "frame": frame, **more})

    async def hello(self, envelope):
        await self.wire.hello(envelope=envelope, capabilities=dict.fromkeys(CAPABILITIES, True),
                              subscribe={"events_mode": "summary", "include_subagents": False})
        welcome, *replies = [json.loads(raw) for raw in self.wire.received]
        sent = json.loads(self.wire.sent[0])
        welcome["auth"]["operator"]["nonce"] = sent["auth_v2"]["proof"] = "0" * 64
        self.keep("out", welcome)
        self.keep("in", sent)
        for frame in replies:
            self.keep("out", frame)
        assert replies[-1]["type"] == "snapshot", replies

    async def listen(self):
        async for raw in self.wire.ws:
            frame = json.loads(raw)
            key = frame.get("request_id")
            self.keep("out", frame, **({"lost": True} if key in self.lost else {}))
            self.lost.discard(key)
            if key in self.waiting:
                self.waiting.pop(key).set_result(frame)

    async def call(self, verb, *, lose=False, **fields):
        self.count += 1
        frame = {"type": verb, "request_id": f"read-{self.count}", **fields}
        key = frame["request_id"]
        if lose:
            self.lost.add(key)
        self.waiting[key] = asyncio.get_running_loop().create_future()
        self.keep("in", frame)
        answer = self.waiting[key]
        await self.wire.ws.send(json.dumps(frame))
        return await asyncio.wait_for(answer, 10)

    async def look(self, saved):
        """Every read of the phone and the Web for both threads. `saved` names the thread of each message."""
        seen = {"list": await self.call(LEDGER + "thread.list", include_context=True, overview=True),
                "app_list": await self.call(LEDGER + "thread.list", include_context=True, overview=True, view="open_attention")}
        for thread in (A, B):
            timeline = dict(thread=thread, full=True)
            seen[thread] = view = {
                "show": await self.call(LEDGER + "thread.show", thread_id=thread, include_context=True,
                                        append_protocol="composite_v2"),
                "timeline": await self.call(LEDGER + "timeline", **timeline)}
            await self.call(LEDGER + "timeline", **timeline, include_milestones=True)
            if rows := view["timeline"].get("entries"):
                await self.call(LEDGER + "timeline", **timeline, after_key=view["timeline"]["next_key"])
                await self.call(LEDGER + "timeline", **timeline, after_key=view["timeline"]["next_key"], include_milestones=True)
                for row in rows:
                    if row["subject_kind"] in ("operator_message", "publication"):
                        await self.call(LEDGER + "timeline", **timeline, limit=1, anchor_key=[
                            row[key] for key in ("happened_at", "subject_id", "subject_kind", "subject_stream")])
            view["status"] = await self.call(LEDGER + "thread.status", thread_id=thread)
            await self.call(LEDGER + "thread.status", thread_id=thread, decisions=True)
            view["pending"] = await self.call(LEDGER + PENDING, thread_id=thread)
            for verb in ("resolve", "history"):
                await self.call(LEDGER + "assistant.home." + verb, thread_id=thread)
            for key, place in saved.items():
                if place == thread:
                    await self.call(LEDGER + "thread.append.status.v2", thread_id=thread, original_request_id=key)
        seen["questions"] = await self.call("prompt.list")
        seen["question"] = await self.call("prompt.status", question_id="q-colour")
        seen["report"] = await self.call("asset.get", stream_id=ONE, asset_id="findings")
        return seen

    def take(self):
        lines, self.lines = self.lines, []
        return json.loads(json.dumps(lines).replace(self.credential, "made-up-credential"))


def expected(state, merged, item, others, words):
    """What states.md says about one state."""
    def handled(owner):
        return owner and {"thread_id": owner[0], "stream_id": owner[1]}
    return {"state": state, "A": A, "B": B, "titles": TITLES, "source": A, "target": B,
            "item": "a-2", "question": "q-colour", "report": {"stream_id": ONE, "asset_id": "findings", "revision": 1},
            "handlers": {"item": handled(item), "question": handled(others), "report": handled(others)},
            "threads": {A: {"merged_into": B if merged else None, "canonical_thread_id": B if merged else A},
                        B: {"merged_into": None, "canonical_thread_id": B}},
            "pages": words}


def problems(seen, want):
    """Where the frames of one state differ from what they should say."""
    found = []

    def same(what, value, wanted):
        if value != wanted:
            found.append(f"{want['state']}: {what} is {value!r}, not {wanted!r}")

    def handler(name, kind):
        owner = want["handlers"][name]
        if owner is None:
            same(name, seen[name]["type"].endswith(".error"), True)
        elif name in seen:
            entry = seen[name].get(kind) or {}
            same(name, (entry.get("current_thread_id"), (entry.get("handler") or {}).get("stream_id")),
                 (owner["thread_id"], owner["stream_id"]))

    handler("question", "question")
    handler("report", "asset")
    merged = want["threads"][A]["merged_into"] is not None
    same("the app's list", {row["thread_id"] for row in seen["app_list"]["threads"]} - {C}, {B} if merged else {A, B})
    for thread in (A, B):
        if want["pages"][thread] is None:
            continue
        view, facts = seen[thread], want["threads"][thread]
        same("the link of " + thread, {key: view["show"].get(key) for key in facts}, facts)
        rows = [row["text"] for row in reversed(view["timeline"].get("entries", []))
                if row["subject_kind"] in ("operator_message", "publication")]
        same("the page of " + thread, rows, want["pages"][thread])
    return found


def store(folder, want, lines, decisions):
    folder.mkdir()
    for name, rows in (("frames.jsonl", lines), ("decisions.jsonl", decisions)):
        (folder / name).write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    (folder / "expected.json").write_text(json.dumps(want, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    sums(folder, sorted(folder.iterdir()))


def sums(folder, files):
    text = "".join(f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.relative_to(folder)}\n" for file in files)
    (folder / "SHA256SUMS").write_text(text)


def test_each_state_on_an_operators_device(tmp_path, monkeypatch):
    target = os.environ.get("COMBINE_RECORDING")
    root = Path(target) if target else tmp_path / "recording"
    root.mkdir()
    found, saved, words = [], {}, {A: [], B: []}

    async def body(h):
        async def pause():
            # The page sorts by time. A reader must not see two messages of one moment.
            await asyncio.sleep(1.1)

        async def said(thread, key, stream=None):
            await write(h, thread, key)
            saved[key] = thread
            words[thread].append(WORDS[key])
            await pause()
            if stream:
                await reply(h, thread, key, stream)
                words[thread].append(ANSWERS[key])
                await pause()

        await join(h, THREE)
        await said(A, "a-1", ONE)
        await said(B, "b-1", TWO)
        await said(A, "a-2")
        await prepare_specialists(h)
        await acting_agent(h, "tag.add", subject="question:q-colour", tag="thread:" + A)
        async with clients(h, tmp_path) as (_, (credential, envelope)), _connection(h.server) as wire:
            device = Device(wire, credential)
            await device.hello(envelope)
            listener = asyncio.create_task(device.listen())

            async def state(name, merged, item, others, pages):
                want = expected(name, merged, item, others, pages)
                seen = await device.look(saved)
                store(root / name, want, device.take(), h.decisions)
                h.decisions = []
                found.extend(problems(seen, want))
                assigned = await h.store.read_feature(lambda conn: thread_leads.current_assignment(conn, A, "a-2"))
                holds = await h.store.read_feature(lambda conn: thread_registry.canonical_thread_id(
                    conn, thread_work.owner(conn, A, "request:a-2")[0]))
                if (holds, assigned["stream_id"]) != item:
                    found.append(f"{name}: a-2 is with {holds} and {assigned}, not {item}")
                return seen

            def both():
                rows = [WORDS["a-1"], ANSWERS["a-1"], WORDS["b-1"], ANSWERS["b-1"], WORDS["a-2"]]
                return rows + words[B][2:]

            await state("before", False, (A, ONE), (A, ONE), {key: list(rows) for key, rows in words.items()})

            await combine(h)
            await said(B, "b-2")
            await state("merged", True, (B, TWO), (B, TWO), {A: both(), B: both()})

            await assign(h, B, THREE)
            await reply(h, B, "b-2", THREE)
            words[B].append(ANSWERS["b-2"])
            await state("replaced", True, (B, THREE), (B, THREE), {A: both(), B: both()})

            await undo(h, **{"a-2": B})
            await state("undone", False, (B, THREE), (A, None), {key: list(rows) for key, rows in words.items()})
            assert await owners(h) == {"a-2": [B]}

            append = dict(thread_id=B, request_id="b-3", input=WORDS["b-3"])
            lost = await device.call(LEDGER + APPEND, lose=True, **append)
            await device.call(LEDGER + "thread.append.status.v2", thread_id=B, original_request_id="b-3")
            again = await device.call(LEDGER + APPEND, **append)
            assert lost == again and again["state"] == "saved", (lost, again)
            saved["b-3"] = B
            words[B].append(WORDS["b-3"])
            await state("lost-retry", False, (B, THREE), (A, None), {key: list(rows) for key, rows in words.items()})

            await end_access(h, A)
            seen = await state("revoked", False, (B, THREE), None, {A: None, B: list(words[B])})
            text = json.dumps(seen)
            found.extend(f"revoked: still shows {word!r}" for word in (
                TITLES[A], WORDS["a-1"], WORDS["a-2"], ANSWERS["a-1"], QUESTION, REPORT) if word in text)

            first = dict(request_id="c-1", input=WORDS["c-1"], linked_from=B)
            lost = await device.call(LEDGER + "thread.start.v2", lose=True, **first)
            await device.call(LEDGER + "thread.start.status.v2", original_request_id="c-1")
            assert await device.call(LEDGER + "thread.start.v2", **first) == lost and lost.get("thread_id") == C, lost
            linked = await device.call(LEDGER + "thread.show", thread_id=C, include_context=True, append_protocol="composite_v2")
            assert linked.get("linked_from") == B, linked
            await state("linked-start", False, (B, THREE), None, {A: None, B: list(words[B])})
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        sums(root, sorted(root.glob("*/SHA256SUMS")))
        assert not found, "\n".join(found)
    journey(tmp_path, monkeypatch, body)
