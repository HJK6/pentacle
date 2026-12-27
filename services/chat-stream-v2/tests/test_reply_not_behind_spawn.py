"""A seat's reply to the operator does not wait for a child that seat is booting."""
import asyncio
from types import SimpleNamespace

import pytest

from front_desk_ingress_replay import DESK, HOST
from spawnctl import SpawnCtl
from store_host_transfer import TransferError, actor_context
from test_reply_not_behind_tell import DONE, Admission, Parked, landed_publication, run, tell, waits

pytestmark = pytest.mark.timeout(60)
PLAIN = {"host": HOST, "role": "worker"}
WHOLE = {"handoff": {"handoff": True}, "handoff_source": {"handoff_from_stream_id": DESK},
         "resume": {"resume_session_id": "synthetic"}, "protected_role": {"role": "assistant"}}


class Launch:
    """The guarded effect of one spawn by the desk, held where the real one boots its child."""

    def __init__(self, h, msg, hold=True):
        self.entered, self.release, self.calls = asyncio.Event(), asyncio.Event(), 0
        if not hold:
            self.release.set()
        sessions = SimpleNamespace(actor_effect_lock=h["server"].host_transfer.actor_lock,
                                   assistant=SimpleNamespace(roles={"assistant"}))
        ctl = SimpleNamespace(sessions=sessions, store=h["store"], _spawn_guarded=self.boot)
        reset = actor_context.set((DESK, h["generation"]))
        try:
            self.task = asyncio.create_task(SpawnCtl._spawn_effect_guarded(ctl, {**PLAIN, **msg}, HOST))
        finally:
            actor_context.reset(reset)

    async def boot(self, msg, local_host, *, admission=None):
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return {"type": "spawn.ok"}


def test_reply_is_published_while_the_seats_spawn_boots(tmp_path):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        launch = Launch(h, {})
        try:
            await asyncio.wait_for(launch.entered.wait(), 3)
            published = await asyncio.wait_for(h["dispatch"](publication, "desk"), 1)
            assert published["type"] == "assistant.publish.ok", published
            assert not launch.task.done()
        finally:
            launch.release.set()
        assert (await asyncio.wait_for(launch.task, DONE))["type"] == "spawn.ok"
    run(body, tmp_path)


def test_spawn_boots_while_the_seats_reply_is_in_flight(tmp_path):
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        slow = Parked(h["server"], "assistant.publish")
        pending = asyncio.create_task(h["dispatch"](publication, "desk"))
        try:
            await asyncio.wait_for(slow.entered.wait(), 3)
            launch = Launch(h, {}, hold=False)
            assert (await asyncio.wait_for(launch.task, 1))["type"] == "spawn.ok"
            assert not pending.done()
        finally:
            slow.release.set()
        assert (await asyncio.wait_for(pending, DONE))["type"] == "assistant.publish.ok"
    run(body, tmp_path)


@pytest.mark.parametrize("kind", sorted(WHOLE))
def test_spawn_that_changes_a_seat_keeps_the_whole_fence(tmp_path, kind):
    """A handoff, a resume and a protected role are not plain launches."""
    async def body(h):
        publication = await landed_publication(h, "operator-reply")
        launch = Launch(h, WHOLE[kind])
        await asyncio.wait_for(launch.entered.wait(), 3)
        reply = Parked(h["server"], "assistant.publish", hold=False)
        publishing = await Admission(h).queued(publication)
        try:
            assert reply.calls == 0, "a reply ran beside a spawn that changes a seat"
        finally:
            launch.release.set()
        await asyncio.wait_for(asyncio.gather(launch.task, publishing), DONE)
        assert reply.calls == 1
    run(body, tmp_path)


def test_tell_and_second_spawn_wait_for_the_spawn_in_flight(tmp_path):
    async def body(h):
        launch = Launch(h, {})
        await asyncio.wait_for(launch.entered.wait(), 3)
        telling = Parked(h["server"], "tell", hold=False)
        admission = Admission(h)
        queued = await admission.queued(tell("tell-behind-spawn"))
        checked = admission.begun
        second = Launch(h, {})
        try:
            # A launch that got the fence checks the seat at once, before it boots anything.
            assert await waits(second.task) and admission.begun == checked, "two launches of one seat ran together"
            assert second.calls == 0
            assert telling.calls == 0, "a tell ran beside the seat's launch"
        finally:
            launch.release.set(); second.release.set()
        await asyncio.wait_for(asyncio.gather(launch.task, second.task, queued), DONE)
        assert telling.calls == 1 and second.calls == 1
    run(body, tmp_path)


def test_transfer_and_handoff_fence_waits_for_a_spawn(tmp_path):
    async def body(h):
        fence = h["server"].host_transfer.actor_lock((DESK, h["generation"]))
        launch = Launch(h, {})
        await asyncio.wait_for(launch.entered.wait(), 3)
        assert fence.locked(), "a transfer would not see this launch"
        whole = asyncio.create_task(fence.acquire())
        try:
            assert await waits(whole), "the whole fence was taken beside a launch in flight"
            launch.release.set()
            await asyncio.wait_for(launch.task, DONE)
            assert await asyncio.wait_for(whole, DONE)
            fence.release()
        finally:
            launch.release.set(); whole.cancel()
        assert not fence.locked()
    run(body, tmp_path)


def test_spawn_with_a_role_that_is_no_name_is_a_plain_launch(tmp_path):
    """A malformed role is refused later by the launch itself, not by the fence."""
    async def body(h):
        launch = Launch(h, {"role": ["assistant"]}, hold=False)
        assert (await asyncio.wait_for(launch.task, DONE))["type"] == "spawn.ok"
    run(body, tmp_path)


def test_spawn_queued_behind_a_transfer_is_checked_again(tmp_path):
    """The seat was retired while its launch waited: no child is booted."""
    async def body(h):
        store, generation = h["store"], h["generation"]
        fence = h["server"].host_transfer.actor_lock((DESK, generation))
        await fence.acquire()  # Transfer and handoff hold the whole fence.
        launch = Launch(h, {}, hold=False)
        try:
            assert await waits(launch.task) and launch.calls == 0

            def retire(conn):
                conn.execute("INSERT INTO v2_host_transfer_retirements VALUES (?,?,?,?)",
                             (DESK, generation, "fixture", 1.0))
                conn.commit()
            await store.submit(retire)
        finally:
            fence.release()
        with pytest.raises(TransferError) as refused:
            await asyncio.wait_for(launch.task, DONE)
        assert refused.value.code == "authority_retired" and launch.calls == 0
    run(body, tmp_path)
