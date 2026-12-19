"""The QA admission/transport boundary survives cancellation and handoff."""

import asyncio
import sys
from types import ModuleType

import pytest

import model_routing_qa as qa
import qa_dispatch
from sessions import VerbError
from test_qa_dispatch_counter import LEAD, META, SHA, send_msg, state


def test_resume_retained_send_before_first_claim(monkeypatch):
    async def journey():
        store, _, tmux, comms, _, _ = await state()
        try:
            worker = await store.fetch_session("localhost", "worker")
            reviewer = await store.fetch_session("localhost", "qa1")

            def opened(conn):
                with conn:
                    qa.record(conn, worker, {})
            await store.submit(opened)
            frame = send_msg("qa1", routing={"version": 1, "complexity": "medium", "candidate": SHA,
                                           "producers": [{"stream_id": worker["stream_id"],
                                                          "generation": worker["session_generation"]}]})
            claim_send = store.claim_or_coalesce_send
            receipt = None

            async def drop_before_claim(**kwargs):
                nonlocal receipt
                if receipt is None:
                    receipt = kwargs["receipt_id"]
                    raise asyncio.CancelledError
                return await claim_send(**kwargs)

            monkeypatch.setattr(store, "claim_or_coalesce_send", drop_before_claim)
            with pytest.raises(asyncio.CancelledError):
                await comms.send(frame)
            assert receipt is not None and not tmux.pastes
            assert await store.get_send_receipt(reviewer["stream_id"], frame["request_id"]) is None
            with pytest.raises(VerbError) as changed_effect:
                await comms.send({**frame, "urgent": True})
            assert changed_effect.value.code == "qa_commission_conflict"
            assert tmux.escapes == 0

            repeated = await comms.send({**frame, "request_id": "fixture-retry-transport"})
            assert repeated["delivery"] == "landed", repeated
            assert repeated["receipt_id"] == receipt
            retained = await store.get_send_receipt(reviewer["stream_id"], frame["request_id"])
            assert retained["receipt_id"] == receipt and retained["delivery"] == "landed"
            assert await store.get_send_receipt(reviewer["stream_id"], "fixture-retry-transport") is None
            assert len(tmux.pastes) == 1

            with pytest.raises(VerbError) as conflicting:
                await comms.send({**frame, "msg_id": 2, "routing": {**frame["routing"], "candidate": "e" * 40}})
            assert conflicting.value.code == "qa_commission_conflict"
            assert len(tmux.pastes) == 1
            await comms.send(frame)
            assert len(tmux.pastes) == 1
        finally:
            store.stop()

    monkeypatch.setattr(qa, "current", lambda _conn: {"mode": "enforce", "revision": 1})
    policy = ModuleType("model_routing")
    policy.check_reviewer = lambda *_args, **_kwargs: {"decision_id": "fixture-decision", "revision": 1}
    monkeypatch.setitem(sys.modules, "model_routing", policy)
    asyncio.run(journey())


def test_governed_handoff_cannot_invent_qa_commission(monkeypatch):
    async def journey():
        store, _, _, _, _, _ = await state()
        try:
            frame = {**META, "handoff": True, "handoff_from_stream_id": LEAD, "role": "qa"}
            row = {"role": "qa", "assigned_spec_id": META["qa_spec_id"]}
            with pytest.raises(VerbError) as refused:
                await qa_dispatch.admit(store, frame, row=row, reviewer="localhost:successor",
                                        generation="fixture-successor", msg_id=0, handoff=True)
            assert refused.value.code == "qa_handoff_unbound"
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_qa_commissions").fetchone()[0]) == 0
        finally:
            store.stop()

    monkeypatch.setattr(qa, "current", lambda _conn: {"mode": "enforce", "revision": 1})
    asyncio.run(journey())
