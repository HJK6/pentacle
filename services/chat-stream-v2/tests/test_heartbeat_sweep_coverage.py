"""Daemon mechanisms that replace the retired desk-heartbeat idle prompt.

The idle "beat" asked the desk model to run `agent-orch work unattended`,
`agent-orch work owed` and `agent-orch prompt list`.  The first two sweeps are
proven by existing item-tracking tests (cited in the evidence log).  These
tests add the direct `prompt list` cases that had no single proving test:

1. an open question awaiting the operator stays quiet (a valid wait is not an alert);
2. a delivered answer reaches the asking seat;
3. a stranded answer (saved, undelivered at daemon restart) is still delivered.

Only the provider pane is synthetic; Notify, the durable outbound queue and the
stores are the production implementations.
"""
import asyncio

import pytest

from notify import Notify, ANSWER_TELL_ID_PREFIX
from notification_answer_fixture import fixture
from test_notify_answer_resolution import _seed_live_shaped_question
from test_notify_durable_answers import answer, state
# Harness reused from the blocked-idle tracking tests (fixtures are re-exported by name).
from test_operator_wait_blocked_idle import (  # noqa: F401
    CAUSE, FIRST, STALE, ask, causes, drain, dispatch, instance, isolated_config,
    notices, tracking_clock, write_fixture,
)

SEAT = "hosta:v2-test"


async def restart_notify(notify, comms, sessions, store, queue, tmp_path):
    await notify.stop()
    restarted = Notify(str(tmp_path / "notifications.db"), comms=comms, sessions=sessions,
                       notice_store=store, outbound=queue)
    await restarted.start()
    return restarted


# ---------------------------------------------------------------------------
# prompt list sweep, case 1: an open question awaiting the operator stays quiet
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_replaces_prompt_list_sweep_open_question_wait_stays_quiet(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        s.inventory.open_questions = s.notify.open_questions_by_spec
        await ask(s, "q-waiting", FIRST)
        # An item old enough to alert as stale-blocked, with its question still open.
        await write_fixture(s, tmp_path, tracking_clock[0] - STALE - 1)
        for _ in range(4):  # several hourly tracking windows
            await drain(s)
            assert await causes(s) == {}
            assert await notices(s) == []
            assert await dispatch(s) == 0
            tracking_clock[0] += 3601
        assert s.provider.pastes == []  # nothing was pasted into any seat
        listed = await s.notify.prompt({"type": "prompt.list", "open": True,
                                        "_auth_context": {"operator_authenticated": True}})
        assert [(q["question_id"], q["state"]) for q in listed["questions"]] == [("q-waiting", "open")]


# ---------------------------------------------------------------------------
# prompt list sweep, case 2: a delivered answer reaches the asking seat
# ---------------------------------------------------------------------------

def test_replaces_prompt_list_sweep_delivered_answer_reaches_asking_seat(tmp_path):
    async def run():
        async with fixture(tmp_path) as (notify, queue, comms, provider, sessions, store):
            q = await _seed_live_shaped_question(notify)
            result = await notify.prompt({"type": "prompt.answer", "question_id": q["question_id"],
                                          "selections": ["approve"],
                                          "_auth_context": {"operator_authenticated": True}})
            assert result["type"] == "prompt.answer.ok"
            assert provider.pastes == []  # saved first; the durable queue owns delivery
            assert await queue.drain_once(force=True) == 1
            [text] = provider.pastes
            assert "approve" in text and ANSWER_TELL_ID_PREFIX + q["notification_id"] in text
            delivered = await store.get_tell_delivery(ANSWER_TELL_ID_PREFIX + q["notification_id"])
            assert delivered["delivery"]["submission_confirmed"] is True
            assert (await state(notify, q))["resolution"]["delivery_status"] == "delivered"
            assert (await notify._db.call("get_agent_question", q["question_id"]))["state"] == "consumed"
            assert await queue.drain_once(force=True) == 0  # and exactly once
            assert len(provider.pastes) == 1
    asyncio.run(run())


# ---------------------------------------------------------------------------
# prompt list sweep, case 3: stranded answers are delivered after restart
# ---------------------------------------------------------------------------

def test_replaces_prompt_list_sweep_stranded_queued_answer_delivers_after_restart(tmp_path):
    """Answer saved and enqueued, daemon restarts before any drain: still delivered once."""
    async def run():
        async with fixture(tmp_path) as (notify, queue, comms, provider, sessions, store):
            q = await _seed_live_shaped_question(notify)
            await answer(notify, q)
            assert provider.pastes == []
            restarted = await restart_notify(notify, comms, sessions, store, queue, tmp_path)
            try:
                assert provider.pastes == []
                await queue.drain_once(force=True)
                await restarted.recover_once()
                await queue.drain_once(force=True)
                assert len(provider.pastes) == 1
                assert (await state(restarted, q))["resolution"]["delivery_status"] == "delivered"
                assert (await restarted._db.call("get_agent_question", q["question_id"]))["state"] == "consumed"
            finally:
                # fixture teardown stops the original notify again; keep it idempotent.
                await restarted.stop()
    asyncio.run(run())


def test_replaces_prompt_list_sweep_stranded_answer_before_question_row_update_delivers_after_restart(tmp_path):
    """Crash after the operator answer is saved on the card but before the question row
    is marked answered (and before any queue row): restart must still deliver it."""
    async def run():
        async with fixture(tmp_path) as (notify, queue, comms, provider, sessions, store):
            q = await _seed_live_shaped_question(notify)
            real_call = notify._db.call

            async def crash_before_question_update(name, *args, **kwargs):
                if name == "answer_agent_question_for_notification":
                    raise asyncio.CancelledError
                return await real_call(name, *args, **kwargs)

            notify._db.call = crash_before_question_update
            with pytest.raises(asyncio.CancelledError):
                await answer(notify, q)
            notify._db.call = real_call
            assert (await state(notify, q))["resolution"]["v2_answer_delivery"]
            restarted = await restart_notify(notify, comms, sessions, store, queue, tmp_path)
            try:
                await queue.drain_once(force=True)
                assert len(provider.pastes) == 1
                assert (await state(restarted, q))["resolution"]["delivery_status"] == "delivered"
                final = await restarted._db.call("get_agent_question", q["question_id"])
                assert final["state"] == "consumed" and final["answer"]["selections"] == ["approve"]
            finally:
                await restarted.stop()
    asyncio.run(run())
