"""Committed send results remain reconcilable for installed clients.

Some installed clients recognize accepted state but not the newer canonical
committed_pending_proof delivery. These checks use the real receipt/dispatch
path; provider input remains isolated behind the existing fake tmux boundary.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from test_send_semantics import FakeTmux, HOST, NAME, _new_comms, _open


TARGET = f"{HOST}:{NAME}"
AUTH = {"operator_principal": "operator:compat-test", "operator_authenticated": True}


@pytest.mark.parametrize("reason", ["body_maybe_pasted", "enter_failed", "submit_unconfirmed"])
def test_pending_result_exposes_accepted_without_changing_delivery_or_ledger(
    tmp_path: Path, reason: str,
) -> None:
    async def go() -> None:
        comms, store, sessions = _new_comms(FakeTmux(), tmp_path)
        try:
            await _open(comms, sessions)
            plan = await comms._prepare_send_plan({
                "stream_id": TARGET, "request_id": "send-compat-pending",
                "optimistic_id": "optimistic_compat_1", "text": "fixture caption",
                "_auth_context": AUTH,
            })
            result = await comms._send_result(
                plan, request_id="send-compat-pending", receipt_id="receipt-compat",
                state="accepted", delivery="committed_pending_proof",
                submission_confirmed=False, reason=reason, attempts=1,
                action_committed=True, confirmation_pending=True,
            )
            assert result.get("state") == "accepted"
            assert result["delivery"] == "committed_pending_proof"
            assert result["submission_confirmed"] is False
            assert result["action_committed"] is True
            assert result["confirmation_pending"] is True
            assert result["do_not_resubmit"] is True
            assert result["reason"] == reason
            assert result["attempts"] == 1
            receipt = await store.get_send_receipt(TARGET, "send-compat-pending")
            assert receipt is not None
            assert (receipt["state"], receipt["delivery"], receipt["submission_confirmed"]) == (
                "accepted", "committed_pending_proof", False,
            )
            assert receipt["optimistic_id"] == "optimistic_compat_1"
            assert receipt["receipt_id"] == "receipt-compat"
        finally:
            store.stop()
    asyncio.run(go())


def test_same_request_pending_replay_exposes_accepted_without_second_dispatch(tmp_path: Path) -> None:
    async def go() -> None:
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            msg = {
                "stream_id": TARGET, "request_id": "send-compat-replay",
                "optimistic_id": "optimistic_compat_replay_1", "text": "fixture caption",
                "_auth_context": AUTH,
            }
            first = await comms.send(msg)
            before_replay = await store.get_send_receipt(TARGET, msg["request_id"])
            replay = await comms.send(msg)
            assert len(tmux.pastes) == 1
            assert replay["coalesced"] is True
            for result in (first, replay):
                assert result.get("state") == "accepted"
                assert result["delivery"] == "committed_pending_proof"
                assert result["submission_confirmed"] is False
                assert result["do_not_resubmit"] is True
            receipt = await store.get_send_receipt(TARGET, msg["request_id"])
            assert receipt is not None and receipt["state"] == "accepted"
            assert receipt["delivery"] == "committed_pending_proof"
            assert receipt["submission_confirmed"] is False
            assert receipt == before_replay
            assert receipt["reason"] == "body_maybe_pasted"
        finally:
            store.stop()
    asyncio.run(go())


def test_user_proof_wins_between_last_poll_and_pending_receipt(tmp_path, monkeypatch):
    """Ingest an exact USER before the send writes its already-decided pending result."""
    from ingest import append_ingested_event
    from v2_runtime import iso_now

    async def go():
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            append_receipt = store.append_send_receipt
            request_id = "send-ingest-between"
            delivered = []

            async def broadcast(frame):
                delivered.append(frame["event"])

            async def append_after_user(**kwargs):
                if kwargs["delivery"] == "committed_pending_proof":
                    assert tmux.pastes == ["native input"]
                    assert await append_ingested_event(store, broadcast, dict(
                        kind="USER", stream_id=TARGET, provider="claude", text=tmux.pastes[0],
                        timestamp=iso_now(), raw={"jsonl_record_uuid": "one", "jsonl_event_index": 0},
                    ), recent_limit=100)
                    receipt = await store.get_send_receipt(TARGET, request_id)
                    assert receipt["submission_confirmed"] is True, receipt
                    assert delivered[0]["receipt_id"] == kwargs["receipt_id"]
                return await append_receipt(**kwargs)

            monkeypatch.setattr(store, "append_send_receipt", append_after_user)
            reply = await comms.send({"stream_id": TARGET, "request_id": request_id, "text": "native input"})
            receipt = await store.get_send_receipt(TARGET, request_id)
            assert reply["delivery"] == receipt["delivery"] == "landed"
            assert reply["submission_confirmed"] is receipt["submission_confirmed"] is True
            assert reply["receipt_id"] == receipt["receipt_id"] == delivered[0]["receipt_id"]
            assert len(delivered) == len(tmux.pastes) == 1
        finally:
            store.stop()

    asyncio.run(go())


@pytest.mark.parametrize("case", ["landed", "wrong_generation", "prior_lifecycle"])
def test_exact_and_rotated_replay_follow_the_physical_receipt(tmp_path, case):
    """Exercise both replay replies and receipts with valid and stale USER occurrences."""
    from ingest import _identity_key, append_ingested_event
    from v2_runtime import iso_now

    async def go():
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)
        original = {"stream_id": TARGET, "request_id": "send-original", "text": "native input",
                    "optimistic_id": "optimistic-replay"}
        rotated = {**original, "request_id": "send-rotated"}

        async def discard(_frame):
            pass

        try:
            await _open(comms, sessions)
            first = await comms.send(original)
            assert first["delivery"] == "committed_pending_proof"
            event = dict(kind="USER", stream_id=TARGET, provider="claude", text=original["text"],
                         timestamp=iso_now(), raw={"jsonl_record_uuid": "one", "jsonl_event_index": 0})
            if case == "wrong_generation":
                event["session_generation"] = "previous-generation"
            if case == "prior_lifecycle":
                # A record already retained under another lifecycle can be
                # read again from the provider transcript on reopen.
                def retain_old_record(conn):
                    with conn:
                        store._insert_session_event_conn(conn, TARGET, "2025-01-01T00:00:00Z",
                                                         event, _identity_key(event))
                await store.submit(retain_old_record)
            await append_ingested_event(store, discard, event, recent_limit=100)
            rotated_reply = await comms.send(rotated)
            exact_reply = await comms.send(original)
            receipt = await store.get_send_receipt(TARGET, original["request_id"])
            mirror = await store.get_send_receipt(TARGET, rotated["request_id"])
            landed = case == "landed"
            assert rotated_reply["coalesced"] and exact_reply["coalesced"]
            assert exact_reply["receipt_id"] == receipt["receipt_id"] == first["receipt_id"]
            for result in (rotated_reply, exact_reply, receipt, mirror):
                assert result["submission_confirmed"] is landed, result
            assert tmux.pastes == [original["text"]]
        finally:
            store.stop()

    asyncio.run(go())


@pytest.mark.parametrize("delivery", ["landed", "not_landed"])
def test_terminal_result_controls_keep_their_existing_shape(tmp_path: Path, delivery: str) -> None:
    async def go() -> None:
        comms, store, sessions = _new_comms(FakeTmux(), tmp_path)
        try:
            await _open(comms, sessions)
            plan = await comms._prepare_send_plan({"stream_id": TARGET, "text": "control"})
            result = await comms._send_result(
                plan, request_id="send-compat-control", receipt_id="receipt-control",
                state=delivery, delivery=delivery, submission_confirmed=delivery == "landed",
            )
            assert "state" not in result
            assert result["delivery"] == delivery
            assert result["submission_confirmed"] is (delivery == "landed")
            assert "do_not_resubmit" not in result
        finally:
            store.stop()
    asyncio.run(go())
