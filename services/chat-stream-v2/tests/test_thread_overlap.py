"""Isolated probes for the native single-answer boundary on a public lead."""

import asyncio

import pytest
import test_send_semantics
from store import Store

from test_assistant_composite_addressing import SEAT_B, SENDER, _run
from test_thread_direct import OPERATOR, install_transcript, native_event, prepare
from test_thread_public_filing import turn
from test_thread_registry import timeline
from thread_filing import ThreadLedgerFiling
from thread_ledger import ThreadLedger

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def restart(h, ledger):
    task = ledger._public_fence_recovery_task
    if task and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert h.store.stop()
    h.store.start()
    h.comms._pane_input_locks.clear()
    ledger = h.ledger = h.server.thread_ledger = ThreadLedger(server=h.server)
    await ledger.initialize()
    return ledger, ThreadLedgerFiling(ledger)


@pytest.mark.parametrize("scenario", ["sequential", "overlap", "restart", "after-receipt", "other-lead"])
def test_direct_overlap(tmp_path, monkeypatch, scenario):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "pair.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        a = await turn(h, SEAT_B, "first")
        other = scenario == "other-lead"
        stream = SENDER if other else SEAT_B
        b = await turn(h, stream, "second") if other else {**a, "request_id": "second", "input": "Question second"}

        async def send(args):
            return await ledger.request("thread.append", args, OPERATOR)

        async def answer(stream, key):
            event = await native_event(h, stream, "Answer " + key, "assistant", "answer-" + key)
            await filing.tick()
            return event

        assert (await send(a))["state"] == "landed"
        if scenario == "after-receipt":
            await filing.tick()
        if scenario == "restart":
            ledger, filing = await restart(h, ledger)
        if scenario not in ("sequential", "other-lead"):
            error = None
            try:
                await send(b)
            except ValueError as exc:
                error = str(exc)
            reservations = await h.store.read_feature(
                lambda c: c.execute(
                    "SELECT request_id FROM v2_thread_public_appends ORDER BY request_id"
                ).fetchall()
            )
            assert (h.inputs_at(SEAT_B), [r[0] for r in reservations]) == (1, ["first"])
            assert error and "pending" in error
            assert (await send(a))["state"] == "landed"
            assert h.inputs_at(SEAT_B) == 1
        if other:
            assert (await send(b))["state"] == "landed"
            fb = await answer(stream, "second")
        fa = await answer(SEAT_B, "first")
        if not other:
            assert (await send(b))["state"] == "landed"
            fb = await answer(stream, "second")
        for check in ("immediate", "restart", "rebuild"):
            if check == "restart":
                ledger, filing = await restart(h, ledger)
            if check == "rebuild":
                await ledger.request("rebuild", {}, OPERATOR)
            await filing.tick()
            for args, eid in ((a, fa), (b, fb)):
                status = await send(args)
                assert status["state"] == "landed"
                assert status["reply"]["event_id"] == eid
                assert status["reply"]["stream_id"] == args["expected_lead"]["stream_id"]
                replies = await timeline(h, args["thread_id"], kind="direct_reply")
                assert [r["subject_id"] for r in replies].count(str(eid)) == 1
            assert h.inputs_at(SEAT_B) == (1 if other else 2)
            assert h.inputs_at(SENDER) == int(other)

    _run(tmp_path, journey, front_desk=True)
