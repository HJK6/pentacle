"""The existing desk notice dispatcher owns a job warning after acceptance."""

import asyncio

import pytest

from outbound_notices import OutboundNoticeQueue
from sessions import VerbError
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_outbound_notices import _stored_notice
from test_right_recipient import Panes
from test_scheduled_job_tell import hello, jobs, warning
from test_wmi_brief_tell_principal import Peer, dispatch


pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
KIND = "scheduled_job_warning"
ACTOR = "scheduled-job:storage-observer"
KEY = "scheduled-warning-" + "1" * 64


def _panes(h, monkeypatch):
    panes = Panes()
    monkeypatch.setattr(h.comms.spawnctl, "tmux", panes)
    for stream in (SEAT_A, SEAT_B):
        panes.reopen(stream.partition(":")[2])
    return panes


def _inputs(panes, seat):
    return panes.typed[panes.active[seat.partition(":")[2]]]


async def _enqueue(h, queue):
    return await queue.enqueue(
        kind=KIND, dedupe_key=KEY, recipient_stream_id=SEAT_A, tell_id=KEY,
        source_stream_id=ACTOR, body=f"BLOCKER Scheduled job {ACTOR}",
        metadata={"recipient_generation": h.gen[SEAT_A]},
    )


async def _expire_lease(store):
    def expire(conn):
        with conn:
            conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (KEY,))
    await store.submit(expire)


def test_warning_reclaims_desk_after_account_control_closes_claimed_seat(tmp_path, monkeypatch):
    async def journey(h):
        panes = _panes(h, monkeypatch)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await _enqueue(h, queue)
        deliver = h.comms.deliver_outbound_notice

        async def close_before_route(message, **kwargs):
            if message["stream_id"] == SEAT_A:
                await h.move_to_b()
                host, _, name = SEAT_A.partition(":")
                closed = await h.store.mark_closed(
                    host, name, close_kind="account_control", reason="fixture closure",
                    closed_at="2026-12-27T17:52:00Z", pane_status="pane_dead",
                    expected_generation=h.gen[SEAT_A],
                )
                assert closed["status"] == "closed"
                await h.sessions.refresh()
            return await deliver(message, **kwargs)

        monkeypatch.setattr(h.comms, "deliver_outbound_notice", close_before_route)
        await queue.drain_once(force=True)
        refused = await _stored_notice(h.store, KEY)
        assert refused["terminal_at"] is None, refused["terminal_reason"]
        assert refused["last_error"] == "seat_closed_by_account_control"
        assert await h.store.get_tell_delivery(KEY) is None
        await queue.drain_once(force=True)
        assert _inputs(panes, SEAT_A) == []
        assert len([line for line in _inputs(panes, SEAT_B) if ACTOR in line]) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("when", ["before-claim", "after-load"])
def test_warning_follows_current_desk_before_input(tmp_path, monkeypatch, when):
    async def journey(h):
        panes = _panes(h, monkeypatch)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await _enqueue(h, queue)
        if when == "before-claim":
            await h.move_to_b()
        else:
            panes.at, panes.after, panes.swap = "load-buffer", True, h.move_to_b
        await queue.drain_once(force=True)
        await queue.drain_once(force=True)
        assert _inputs(panes, SEAT_A) == []
        assert len([line for line in _inputs(panes, SEAT_B) if ACTOR in line]) == 1
        assert (await _stored_notice(h.store, KEY))["recipient_stream_id"] == SEAT_B
        delivery = (await h.store.get_tell_delivery(KEY))["delivery"]
        assert delivery["sender_verified"] is True
        assert delivery["sender_kind"] == "service" and delivery["sender_service_id"] == ACTOR

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("interruption", ["load-timeout", "crash-after-load", "crash-after-reserve"])
def test_warning_retries_only_without_input_reservation(tmp_path, monkeypatch, interruption):
    async def journey(h):
        panes = _panes(h, monkeypatch)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await _enqueue(h, queue)
        real_run = panes.run
        step = "paste-buffer" if interruption == "crash-after-reserve" else "load-buffer"

        async def interrupted(command, *args, **kwargs):
            if command != step:
                return await real_run(command, *args, **kwargs)
            if interruption == "load-timeout":
                raise VerbError("tmux_timeout", "fixture load-buffer timed out")
            if interruption == "crash-after-load":
                await real_run(command, *args, **kwargs)
            raise asyncio.CancelledError

        with monkeypatch.context() as patch:
            patch.setattr(panes, "run", interrupted)
            if interruption == "load-timeout":
                await queue.drain_once(force=True)
            else:
                with pytest.raises(asyncio.CancelledError):
                    await queue.drain_once(force=True)
        assert _inputs(panes, SEAT_A) == []
        await _expire_lease(h.store)
        await h.move_to_b()
        restarted_queue = OutboundNoticeQueue(h.store, h.comms)
        await restarted_queue.drain_once(force=True)
        await restarted_queue.drain_once(force=True)
        row = await _stored_notice(h.store, KEY)
        assert _inputs(panes, SEAT_A) == []
        if interruption == "crash-after-reserve":
            assert _inputs(panes, SEAT_B) == []
            assert row["recipient_stream_id"] == SEAT_A
        else:
            assert len([line for line in _inputs(panes, SEAT_B) if ACTOR in line]) == 1
            assert row["recipient_stream_id"] == SEAT_B

    _run(tmp_path, journey, front_desk=True)


def test_warning_accepts_one_durable_row_without_pasting(jobs, tmp_path):
    async def journey(h):
        token = jobs[ACTOR]
        peers = [Peer(), Peer()]
        for peer in peers:
            assert (await dispatch(h.server, peer, hello(ACTOR, token)))["type"] == "ready"
        replies = await asyncio.gather(*(
            dispatch(h.server, peer, warning(ACTOR, token)) for peer in peers
        ))
        keys = {reply.get("notice_id") for reply in replies}
        assert all(reply.get("status") == "accepted" for reply in replies), replies
        assert len(keys) == 1 and None not in keys
        row = await _stored_notice(h.store, keys.pop())
        assert row["kind"] == KIND and row["source_stream_id"] == ACTOR
        assert ACTOR in row["body"] and not h.tmux.inputs
        await h.move_to_b()
        claim = await h.store.claim_outbound_notice(row["notice_id"], owner="fixture", lease_s=20)
        assert claim["recipient_stream_id"] == SEAT_B
        changed = await dispatch(h.server, peers[0], warning(ACTOR, token, count=2))
        assert changed["type"] == "scheduled_job.warning.error"
        retry = await dispatch(h.server, peers[0], warning(ACTOR, token))
        assert retry["notice_id"] == row["notice_id"]
        assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)
