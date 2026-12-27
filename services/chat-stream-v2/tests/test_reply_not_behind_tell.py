"""A seat's reply to the operator does not wait for that seat's tell at another pane."""
import asyncio

import pytest

from front_desk_ingress_replay import harness, ASSISTANT, DESK, HOST
from store_host_transfer import TransferError

pytestmark = pytest.mark.timeout(60)
PEER = HOST + ":peer"
DONE = 20  # A tell to a seat without a transcript waits for its submission evidence.


def run(body, tmp_path):
    async def main():
        async with harness(tmp_path) as h:
            await body(h)
    asyncio.run(main())


class Parked:
    """Wrap one wire handler: record each entry and hold it until released."""

    def __init__(self, server, verb, order=None, hold=True):
        self.verb, self.order, self.hold = verb, order, hold
        self.entered, self.release, self.calls = asyncio.Event(), asyncio.Event(), 0
        self.original = server.handlers[verb]
        server.handlers[verb] = self

    async def __call__(self, msg, **kwargs):
        self.calls += 1
        if self.order is not None:
            self.order.append(self.verb)
        self.entered.set()
        if self.hold:
            await self.release.wait()
        return await self.original(msg, **kwargs)


def tell(identity, **extra):
    return {"type": "tell", "request_id": identity, "tell_id": identity, "to_stream_id": PEER,
            "message": "Synthetic commission", **extra}


def classify(identity):
    return {"type": "assistant.classify", "request_id": identity, "composite_stream_id": ASSISTANT,
            "dispatch_id": "none", "inputs": {}}


async def landed_publication(h, identity):
    """An operator message that reached the desk, and the final answer to it."""
    sent = await h["dispatch"]({"type": "send", "stream_id": ASSISTANT, "msg_id": identity,
                                "request_id": identity, "text": "Synthetic operator request"}, "operator")
    assert not str(sent.get("type", "")).endswith(".error"), sent
    route = None
    for _ in range(200):
        route = await h["store"].get_assistant_composite_route(stream_id=ASSISTANT, input_identity=identity)
        if route and route["delivery_state"] == "landed":
            break
        await asyncio.sleep(.01)
    assert route and route["delivery_state"] == "landed", route
    return {"type": "assistant.publish", "request_id": "publish:" + route["dispatch_id"],
            "composite_stream_id": ASSISTANT, "dispatch_id": route["dispatch_id"],
            "reply_to_message_id": identity, "reply_to_question_id": None, "publish_kind": "prose",
            "response_state": "final", "message": "Synthetic final answer",
            "attachment_ids": [], "evidence_refs": []}


def settled_tell(reply):
    """The fence does not decide how a tell ends. It only has to have run and answered."""
    return str(reply.get("type", "")).startswith("tell.")


class Admission:
    """Count the seat's current-actor checks: one before the fence and one inside it.

    A command that has finished the first and not begun the second is waiting
    at the fence. Nothing runs between the first check and the fence, so this
    needs no timed wait and cannot pass because a slow host had not got there yet.
    """

    def __init__(self, h):
        self.store, self.actor = h["store"], (DESK, h["generation"])
        self.begun = self.finished = 0
        self.progress, self.refuse = asyncio.Event(), None
        self.original = self.store.require_current_actor
        self.store.require_current_actor = self
        self.dispatch = h["dispatch"]

    async def __call__(self, *actor):
        if tuple(actor) != self.actor:
            return await self.original(*actor)
        self.begun += 1
        try:
            if self.refuse is not None and self.begun > self.refuse[0]:
                raise TransferError(self.refuse[1])
            return await self.original(*actor)
        finally:
            self.finished += 1
            self.progress.set()

    async def queued(self, frame):
        """Send one desk command and return it once it waits at the fence."""
        begun, finished = self.begun, self.finished
        task = asyncio.create_task(self.dispatch(frame, "desk"))
        while self.finished == finished and not task.done():
            self.progress.clear()
            await asyncio.wait_for(self.progress.wait(), 5)
        assert self.begun == begun + 1 and not task.done(), "the command was not held at the seat fence"
        return task


async def waits(task):
    """A direct taker of a free fence finishes in its first step."""
    await asyncio.sleep(0); await asyncio.sleep(0)
    return not task.done()


def test_reply_is_published_while_the_seats_tell_is_in_flight(tmp_path):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        slow = Parked(h["server"], "tell")
        classified = Parked(h["server"], "assistant.classify", hold=False)
        pending = asyncio.create_task(h["dispatch"](tell("tell-slow"), "desk"))
        try:
            await asyncio.wait_for(slow.entered.wait(), 3)
            # The classification may refuse this synthetic input. It must be decided, not queued.
            decided = await asyncio.wait_for(h["dispatch"](classify("classify-now"), "desk"), 1)
            assert classified.calls == 1 and decided["type"].startswith("assistant.classify"), decided
            published = await asyncio.wait_for(h["dispatch"](publication, "desk"), 1)
            assert published["type"] == "assistant.publish.ok", published
            assert not pending.done() and slow.calls == 1
            again = await asyncio.wait_for(h["dispatch"](publication, "desk"), 1)
            assert again["duplicate"] is True, again
        finally:
            slow.release.set()
        sent = await asyncio.wait_for(pending, DONE)
        assert settled_tell(sent), sent
    run(body, tmp_path)


def test_reply_runs_while_another_command_queues_behind_the_tell(tmp_path):
    """A queued command holds no reply side until the tell ahead of it has finished."""
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        slow = Parked(h["server"], "tell")
        other = Parked(h["server"], "spawn_status", hold=False)
        pending = asyncio.create_task(h["dispatch"](tell("tell-slow"), "desk"))
        await asyncio.wait_for(slow.entered.wait(), 3)
        queued = await Admission(h).queued({"type": "spawn_status", "request_id": "queued"})
        try:
            assert other.calls == 0
            published = await asyncio.wait_for(h["dispatch"](publication, "desk"), 1)
            assert published["type"] == "assistant.publish.ok", published
        finally:
            slow.release.set()
        await asyncio.wait_for(asyncio.gather(pending, queued), DONE)
        assert other.calls == 1
    run(body, tmp_path)


@pytest.mark.timeout(120)
def test_real_tell_and_real_reply_overlapped_leave_the_records_of_a_sequence(tmp_path):
    """Nothing is wrapped but the pane: the tell is held at its paste while the reply publishes."""
    async def scenario(root, overlap):
        async with harness(root) as h:
            publication = await landed_publication(h, "operator-reply")
            provider, entered, release, peer_pastes = h["provider"], asyncio.Event(), asyncio.Event(), []
            paste = provider.paste

            async def at_pane(name, text, **kwargs):
                if name != "v2-test":
                    peer_pastes.append(name)
                    entered.set()
                    if overlap:
                        await release.wait()
                return await paste(name, text, **kwargs)
            provider.paste = at_pane
            telling = asyncio.create_task(h["dispatch"](tell("tell-real"), "desk"))
            try:
                if overlap:
                    await asyncio.wait_for(entered.wait(), DONE)
                else:
                    await asyncio.wait_for(telling, 20)
                published = await asyncio.wait_for(h["dispatch"](publication, "desk"), 2)
                assert not overlap or not telling.done(), "the tell was not in flight during the reply"
            finally:
                release.set()
            sent = await asyncio.wait_for(telling, 20)
            row = await h["store"].get_tell_delivery("tell-real")
            return {"published": published["type"], "duplicate": published.get("duplicate"),
                    "tell": sent.get("type"), "tell_status": sent.get("delivery_status"),
                    "tell_error": sent.get("error_code"), "peer_pastes": peer_pastes,
                    "tell_row": None if row is None else (row["reply"].get("type"), row["reply"].get("delivery_status")),
                    "counts": await h["counts"]()}

    async def body():
        (tmp_path / "sequence").mkdir(); (tmp_path / "overlap").mkdir()
        sequence = await scenario(tmp_path / "sequence", False)
        overlapped = await scenario(tmp_path / "overlap", True)
        assert sequence["published"] == "assistant.publish.ok" and sequence["peer_pastes"], sequence
        assert overlapped == sequence
    asyncio.run(body())


def test_whole_fence_cancelled_while_waiting_frees_its_command_side(tmp_path):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        fence = h["server"].host_transfer.actor_lock((DESK, h["generation"]))
        slow = Parked(h["server"], "assistant.publish")
        pending = asyncio.create_task(h["dispatch"](publication, "desk"))
        await asyncio.wait_for(slow.entered.wait(), 3)
        whole = asyncio.create_task(fence.acquire())
        try:
            assert await waits(whole) and fence.commands.locked()
            queued = await Admission(h).queued({"type": "spawn_status", "request_id": "queued"})
            # A transfer that gives up and a command whose client left both stop waiting.
            whole.cancel(); queued.cancel()
            await asyncio.gather(whole, queued, return_exceptions=True)
            assert not fence.commands.locked() and fence.replies.locked()
            sent = await asyncio.wait_for(h["dispatch"](tell("tell-after-cancel"), "desk"), DONE)
            assert settled_tell(sent), sent
        finally:
            slow.release.set()
        assert (await asyncio.wait_for(pending, DONE))["type"] == "assistant.publish.ok"
        assert not fence.locked()
    run(body, tmp_path)


@pytest.mark.parametrize("verb", ["tell", "assistant.publish", "assistant.classify"])
def test_command_queued_behind_a_transfer_is_checked_again(tmp_path, verb):
    """The seat was retired while its command waited: nothing of that command runs."""
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        store, generation = h["store"], h["generation"]
        fence = h["server"].host_transfer.actor_lock((DESK, generation))
        await fence.acquire()  # Transfer and handoff hold the whole fence.
        handler = Parked(h["server"], verb, hold=False)
        frame = {"tell": tell("tell-queued"), "assistant.publish": publication,
                 "assistant.classify": classify("classify-queued")}[verb]
        queued = await Admission(h).queued(frame)
        try:
            assert handler.calls == 0

            def retire(conn):
                conn.execute("INSERT INTO v2_host_transfer_retirements VALUES (?,?,?,?)",
                             (DESK, generation, "fixture", 1.0))
                conn.commit()
            await store.submit(retire)
        finally:
            fence.release()
        refused = await asyncio.wait_for(queued, DONE)
        assert refused.get("error_code") == "authority_retired" and handler.calls == 0, refused
    run(body, tmp_path)


def test_note_that_cites_a_tell_waits_for_the_seats_tells(tmp_path):
    """The cited tell has settled before the note is checked against it."""
    async def body(h):
        slow = Parked(h["server"], "tell")
        note = Parked(h["server"], "assistant.publish", hold=False)
        pending = asyncio.create_task(h["dispatch"](tell("tell-cited"), "desk"))
        await asyncio.wait_for(slow.entered.wait(), 3)
        citing = await Admission(h).queued({
            "type": "assistant.publish", "request_id": "note-cites-tell", "composite_stream_id": ASSISTANT,
            "publish_kind": "prose", "message": "Synthetic relay", "note_type": "relay", "ref": "tell:tell-cited",
            "attachment_ids": [], "evidence_refs": []})
        try:
            assert note.calls == 0, "the note was checked before its tell settled"
        finally:
            slow.release.set()
        assert settled_tell(await asyncio.wait_for(pending, DONE))
        await asyncio.wait_for(citing, DONE)
        assert note.calls == 1
    run(body, tmp_path)


def test_tell_is_sent_while_the_seats_reply_is_in_flight(tmp_path):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        slow = Parked(h["server"], "assistant.publish")
        pending = asyncio.create_task(h["dispatch"](publication, "desk"))
        try:
            await asyncio.wait_for(slow.entered.wait(), 3)
            sent = await asyncio.wait_for(h["dispatch"](tell("tell-now"), "desk"), DONE)
            assert settled_tell(sent), sent
            assert not pending.done()
        finally:
            slow.release.set()
        assert (await asyncio.wait_for(pending, DONE))["type"] == "assistant.publish.ok"
    run(body, tmp_path)


def test_replies_of_one_seat_keep_their_order(tmp_path):
    async def body(h):
        order = []
        publication = await landed_publication(h, "operator-reply")
        first = Parked(h["server"], "assistant.classify", order)
        second = Parked(h["server"], "assistant.publish", order, hold=False)
        classifying = asyncio.create_task(h["dispatch"](classify("classify-first"), "desk"))
        await asyncio.wait_for(first.entered.wait(), 3)
        publishing = await Admission(h).queued(publication)
        try:
            assert second.calls == 0, "the publication overtook its classification"
        finally:
            first.release.set()
        await asyncio.wait_for(classifying, DONE)
        assert (await asyncio.wait_for(publishing, DONE))["type"] == "assistant.publish.ok"
        assert order == ["assistant.classify", "assistant.publish"]
    run(body, tmp_path)


@pytest.mark.parametrize("holder", ["spawn_status", "tell_rule"])
def test_every_other_command_still_excludes_reply_and_tell(tmp_path, holder):
    """Only a plain tell and a reply may overlap. A ruled tell is an execution."""
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        verb = "tell" if holder == "tell_rule" else holder
        slow = Parked(h["server"], verb)
        frame = (tell("tell-rule", advisor_rule_message_id="synthetic-rule") if holder == "tell_rule"
                 else {"type": verb, "request_id": "held-command"})
        held = asyncio.create_task(h["dispatch"](frame, "desk"))
        await asyncio.wait_for(slow.entered.wait(), 3)
        reply = Parked(h["server"], "assistant.publish", hold=False)
        admission = Admission(h)
        publishing = await admission.queued(publication)
        telling = await admission.queued(tell("tell-after"))
        try:
            assert reply.calls == 0, "a reply ran beside another command"
            assert slow.calls == 1, "a tell ran beside another command"
        finally:
            slow.release.set()
        await asyncio.wait_for(held, DONE)
        assert (await asyncio.wait_for(publishing, DONE))["type"] == "assistant.publish.ok"
        assert settled_tell(await asyncio.wait_for(telling, DONE))
    run(body, tmp_path)


@pytest.mark.parametrize("verb", ["tell", "assistant.publish"])
def test_transfer_and_handoff_fence_waits_for_tell_and_for_reply(tmp_path, verb):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        fence = h["server"].host_transfer.actor_lock((DESK, h["generation"]))
        assert not fence.locked()
        slow = Parked(h["server"], verb)
        pending = asyncio.create_task(h["dispatch"](tell("tell-slow") if verb == "tell" else publication, "desk"))
        await asyncio.wait_for(slow.entered.wait(), 3)
        assert fence.locked(), "a transfer would not see this command"
        whole = asyncio.create_task(fence.acquire())
        held = False
        try:
            assert await waits(whole), "the whole fence was taken beside a command in flight"
            slow.release.set()
            await asyncio.wait_for(pending, DONE)
            held = await asyncio.wait_for(whole, DONE)
            # While a transfer or handoff holds the fence, neither kind of command runs.
            later = {name: Parked(h["server"], name, hold=False) for name in ("tell", "assistant.classify")}
            admission = Admission(h)
            telling = await admission.queued(tell("tell-late"))
            classifying = await admission.queued(classify("classify-late"))
            assert not any(item.calls for item in later.values()), "a command ran inside a held fence"
        finally:
            slow.release.set()
            if held:
                fence.release()
            else:
                whole.cancel()
        await asyncio.wait_for(asyncio.gather(telling, classifying), DONE)
        assert all(item.calls == 1 for item in later.values()) and not fence.locked()
    run(body, tmp_path)


def test_queued_reply_of_a_replaced_generation_is_refused(tmp_path):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        first = Parked(h["server"], "assistant.classify")
        second = Parked(h["server"], "assistant.publish", hold=False)
        classifying = asyncio.create_task(h["dispatch"](classify("classify-first"), "desk"))
        await asyncio.wait_for(first.entered.wait(), 3)
        admission = Admission(h)
        publishing = await admission.queued(publication)
        # The generation is replaced while the publication waits: its check inside the fence refuses.
        admission.refuse = (admission.begun, "actor_generation_changed")
        first.release.set()
        await asyncio.wait_for(classifying, DONE)
        refused = await asyncio.wait_for(publishing, DONE)
        assert refused.get("error_code") == "actor_generation_changed" and second.calls == 0, refused
    run(body, tmp_path)
