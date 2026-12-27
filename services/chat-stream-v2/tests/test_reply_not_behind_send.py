"""A seat's reply to the operator does not wait for that seat's send to another pane."""
import asyncio

import pytest

from front_desk_ingress_replay import DESK
from test_reply_not_behind_tell import DONE, PEER, Admission, Parked, classify, landed_publication, run, tell, waits

pytestmark = pytest.mark.timeout(60)


class Held(Parked):
    """Hold a send at its handler, then answer it without touching a pane."""

    async def __call__(self, msg, **kwargs):
        self.calls += 1
        self.entered.set()
        if self.hold:
            await self.release.wait()
        return {"type": "send.result", "delivery": "synthetic"}


def send(identity):
    return {"type": "send", "request_id": identity, "to_stream_id": PEER, "text": "Synthetic input"}


def test_reply_is_published_while_the_seats_send_is_in_flight(tmp_path):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        slow = Held(h["server"], "send")
        classified = Parked(h["server"], "assistant.classify", hold=False)
        pending = asyncio.create_task(h["dispatch"](send("send-slow"), "desk"))
        try:
            await asyncio.wait_for(slow.entered.wait(), 3)
            # The classification may refuse this synthetic input. It must be decided, not queued.
            decided = await asyncio.wait_for(h["dispatch"](classify("classify-now"), "desk"), 1)
            assert classified.calls == 1 and decided["type"].startswith("assistant.classify"), decided
            published = await asyncio.wait_for(h["dispatch"](publication, "desk"), 1)
            assert published["type"] == "assistant.publish.ok", published
            assert not pending.done() and slow.calls == 1
        finally:
            slow.release.set()
        assert (await asyncio.wait_for(pending, DONE))["type"] == "send.result"
    run(body, tmp_path)


def test_send_is_admitted_while_the_seats_reply_is_in_flight(tmp_path):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        slow = Parked(h["server"], "assistant.publish")
        sending = Held(h["server"], "send", hold=False)
        pending = asyncio.create_task(h["dispatch"](publication, "desk"))
        try:
            await asyncio.wait_for(slow.entered.wait(), 3)
            sent = await asyncio.wait_for(h["dispatch"](send("send-now"), "desk"), 1)
            assert sent["type"] == "send.result" and sending.calls == 1, sent
            assert not pending.done()
        finally:
            slow.release.set()
        assert (await asyncio.wait_for(pending, DONE))["type"] == "assistant.publish.ok"
    run(body, tmp_path)


@pytest.mark.parametrize("first", ["send", "tell"])
def test_sends_and_tells_of_one_seat_keep_their_order(tmp_path, first):
    async def body(h):
        sending = Held(h["server"], "send", hold=first == "send")
        telling = Parked(h["server"], "tell", hold=first == "tell")
        slow, later = (sending, telling) if first == "send" else (telling, sending)
        frames = {"send": send("send-ordered"), "tell": tell("tell-ordered")}
        pending = asyncio.create_task(h["dispatch"](frames[first], "desk"))
        await asyncio.wait_for(slow.entered.wait(), 3)
        queued = await Admission(h).queued(frames["tell" if first == "send" else "send"])
        try:
            assert later.calls == 0, "a later command to a pane overtook the one in flight"
        finally:
            slow.release.set()
        await asyncio.wait_for(asyncio.gather(pending, queued), DONE)
        assert later.calls == 1
    run(body, tmp_path)


def test_send_with_operator_authority_keeps_the_whole_fence(tmp_path):
    """Such a send can enter the conversation as the input that a reply then answers."""
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        h["server"]._seat_operator_authority = True
        slow = Held(h["server"], "send")
        reply = Parked(h["server"], "assistant.publish", hold=False)
        pending = asyncio.create_task(h["dispatch"](send("send-as-operator"), "desk"))
        await asyncio.wait_for(slow.entered.wait(), 3)
        publishing = await Admission(h).queued(publication)
        try:
            assert reply.calls == 0, "a reply ran beside a send with operator authority"
        finally:
            slow.release.set()
        await asyncio.wait_for(asyncio.gather(pending, publishing), DONE)
        assert reply.calls == 1
    run(body, tmp_path)


def test_transfer_and_handoff_fence_waits_for_a_send(tmp_path):
    async def body(h):
        fence = h["server"].host_transfer.actor_lock((DESK, h["generation"]))
        slow = Held(h["server"], "send")
        pending = asyncio.create_task(h["dispatch"](send("send-slow"), "desk"))
        await asyncio.wait_for(slow.entered.wait(), 3)
        assert fence.locked(), "a transfer would not see this send"
        whole = asyncio.create_task(fence.acquire())
        held = False
        try:
            assert await waits(whole), "the whole fence was taken beside a send in flight"
            slow.release.set()
            await asyncio.wait_for(pending, DONE)
            held = await asyncio.wait_for(whole, DONE)
            # While a transfer or handoff holds the fence, no send runs.
            late = await Admission(h).queued(send("send-late"))
            assert slow.calls == 1, "a send ran inside a held fence"
        finally:
            slow.release.set()
            if held:
                fence.release()
            else:
                whole.cancel()
        await asyncio.wait_for(late, DONE)
        assert slow.calls == 2 and not fence.locked()
    run(body, tmp_path)


def test_send_queued_behind_a_transfer_is_checked_again(tmp_path):
    """The seat was retired while its send waited: nothing of that send runs."""
    async def body(h):
        store, generation = h["store"], h["generation"]
        fence = h["server"].host_transfer.actor_lock((DESK, generation))
        await fence.acquire()  # Transfer and handoff hold the whole fence.
        handler = Held(h["server"], "send", hold=False)
        queued = await Admission(h).queued(send("send-queued"))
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
