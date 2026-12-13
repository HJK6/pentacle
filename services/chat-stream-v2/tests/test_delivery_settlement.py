"""Deadline settlement and adverse-outcome notices for committed deliveries."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

import outbound_notices as notices_module
import store_routing
from main import assemble_sessions
from outbound_notices import NOTICE_KIND_REPORT, OutboundNoticeConfig, OutboundNoticeQueue
from store import Store

NOW = 2_000_000_000.0


def _config(**overrides: object) -> OutboundNoticeConfig:
    return OutboundNoticeConfig(**{"lease_s": 0.1, "max_attempts": 1, **overrides})


class _PendingComms:
    async def deliver_outbound_notice(self, message: dict, *, check_existing: bool = False) -> dict:
        return {"type": "tell.ok", "tell_id": message["tell_id"], "to_stream_id": message["to_stream_id"],
                "delivery_status": "proof_pending", "submission_confirmed": False, "proof_state": "pending"}


class _ReplyComms:
    def __init__(self, reply: dict) -> None:
        self.reply = reply
        self.calls = 0

    async def deliver_outbound_notice(self, message: dict, *, check_existing: bool = False) -> dict:
        self.calls += 1
        return dict(self.reply)


class _CodedError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(f"{code}: recipient gone")
        self.code = code


class _RaisingComms:
    def __init__(self, code: str) -> None:
        self.code = code

    async def deliver_outbound_notice(self, message: dict, *, check_existing: bool = False) -> dict:
        raise _CodedError(self.code)


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(notices_module.time, "time", lambda: NOW)
    return NOW


def _run(body):
    async def run():
        store = Store(":memory:")
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            await sessions.open("hosta", "parent", provider="codex")
            await sessions.open("hosta", "child", provider="codex")
            return await body(store)
        finally:
            store.stop()
    return asyncio.run(run())


async def _enqueue(queue, notice_id, *, kind="test", age_s=60.0, source="hosta:child",
                   recipient="hosta:parent"):
    return await queue.enqueue(
        kind=kind, dedupe_key=f"{kind}:{notice_id}", recipient_stream_id=recipient,
        tell_id=notice_id, body="durable body", source_stream_id=source,
        created_at=notices_module._iso_from_epoch(NOW - age_s),
    )


async def _row(store, notice_id):
    return await store.submit(lambda conn: (
        dict(r) if (r := conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?",
                                       (notice_id,)).fetchone()) else None))


async def _outcomes(store):
    return await store.submit(lambda conn: [dict(r) for r in conn.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind='delivery_outcome' ORDER BY created_at")])


PAST = notices_module.__dict__.get("PROOF_SETTLE_S", 1800.0) + 1.0


# C1 ---------------------------------------------------------------------

def test_before_deadline_keeps_rearm(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _enqueue(queue, "n-early", age_s=60.0)
        assert await queue.deliver_now("n-early") is False
        row = await _row(store, "n-early")
        assert row["terminal_at"] is None and row["last_error"] == "submission_proof_pending"
        assert await _outcomes(store) == []
    _run(body)


def test_outbox_proof_pending_settles_once_after_deadline(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _enqueue(queue, "n-late", age_s=PAST)
        assert await queue.deliver_now("n-late") is False
        row = await _row(store, "n-late")
        assert row["terminal_at"] and row["terminal_reason"].startswith("unproved_after_deadline")
        assert row["notice_id"] == row["tell_id"] == "n-late"
        assert json.loads(row["metadata"])["delivery_undeliverable"] is True
    _run(body)


def test_timed_wake_notice_settles_under_outbox_owner(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _enqueue(queue, "n-wake", kind="wake", age_s=PAST, source=None)
        assert await queue.deliver_now("n-wake") is False
        row = await _row(store, "n-wake")
        assert row["terminal_reason"].startswith("unproved_after_deadline")
        assert [o["dedupe_key"] for o in await _outcomes(store)] == ["outcome:n-wake"]
    _run(body)


def test_repeated_settlement_claims_add_nothing(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _enqueue(queue, "n-rep", age_s=PAST)
        await queue.deliver_now("n-rep")
        first = await _row(store, "n-rep")
        assert await queue.deliver_now("n-rep") is False
        assert await _row(store, "n-rep") == first
        assert len(await _outcomes(store)) == 1
    _run(body)


# C3 ---------------------------------------------------------------------

def test_adverse_terminal_enqueues_one_outcome_in_same_transaction(clock, monkeypatch):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _enqueue(queue, "n-out", age_s=PAST)
        await _enqueue(queue, "n-rep-out", kind=NOTICE_KIND_REPORT, age_s=PAST)
        await queue.deliver_now("n-out")
        await queue.deliver_now("n-rep-out")
        outcomes = {o["dedupe_key"]: o for o in await _outcomes(store)}
        assert set(outcomes) == {"outcome:n-out", "outcome:n-rep-out"}
        # Sender for an ordinary tell; the parent (recipient) for a report notice.
        assert outcomes["outcome:n-out"]["recipient_stream_id"] == "hosta:child"
        assert outcomes["outcome:n-rep-out"]["recipient_stream_id"] == "hosta:parent"
        text = outcomes["outcome:n-out"]["body"]
        for part in ("n-out", "test", "hosta:parent", "unproved_after_deadline", "next_action"):
            assert part in text

        # Atomicity: a failing outcome insert rolls the terminal write back.
        def boom(conn, row, reason):
            raise sqlite3.OperationalError("injected")
        monkeypatch.setattr(store_routing, "enqueue_delivery_outcome_conn", boom)
        await _enqueue(queue, "n-atomic", age_s=PAST)
        with pytest.raises(sqlite3.OperationalError):
            await queue.deliver_now("n-atomic")
        assert (await _row(store, "n-atomic"))["terminal_at"] is None
    _run(body)


def test_transport_terminal_enqueues_one_outcome(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _RaisingComms("unknown_session"), config=_config())
        await _enqueue(queue, "n-gone", age_s=1.0)
        await queue.deliver_now("n-gone")
        assert (await _row(store, "n-gone"))["terminal_at"]
        assert [o["dedupe_key"] for o in await _outcomes(store)] == ["outcome:n-gone"]
    _run(body)


@pytest.mark.parametrize("reply", [
    {"error_code": "pool_at_cap"},
    {"assistant_backend_ingress": "persisted_suppressed"},
], ids=["pool_refusal", "persisted_suppressed"])
def test_excluded_terminals_enqueue_nothing(clock, reply):
    async def body(store):
        queue = OutboundNoticeQueue(store, _ReplyComms(reply), config=_config())
        await _enqueue(queue, "n-excl", age_s=1.0)
        await queue.deliver_now("n-excl")
        assert (await _row(store, "n-excl"))["terminal_at"]
        assert await _outcomes(store) == []
    _run(body)


def test_outcome_notice_terminal_enqueues_nothing(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _RaisingComms("unknown_session"), config=_config())
        await _enqueue(queue, "n-o", kind="delivery_outcome", age_s=1.0)
        await queue.deliver_now("n-o")
        assert (await _row(store, "n-o"))["terminal_at"]
        assert [o["notice_id"] for o in await _outcomes(store)] == ["n-o"]
    _run(body)


def test_losing_concurrent_terminal_writes_nothing(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _enqueue(queue, "n-race", age_s=PAST)
        await queue.deliver_now("n-race")
        lost = await store.terminal_outbound_notice(
            "n-race", owner=queue.owner, reason="retry_budget_exhausted: late", next_action="x",
            undeliverable=True)
        assert lost is False
        assert len(await _outcomes(store)) == 1
    _run(body)


def test_crash_between_terminal_and_drain_replays_once(clock, tmp_path):
    async def run():
        path = str(tmp_path / "sessions.db")
        store = Store(path)
        store.start()
        try:
            queue = OutboundNoticeQueue(store, _RaisingComms("unknown_session"), config=_config())
            await _enqueue(queue, "n-crash", age_s=1.0)
            await queue.deliver_now("n-crash")
        finally:
            store.stop()
        store = Store(path)
        store.start()
        try:
            row = await _row(store, "n-crash")
            # A replay of the helper after restart must not add a second outcome.
            await store.submit(lambda conn: store_routing.enqueue_delivery_outcome_conn(
                conn, row, row["terminal_reason"]))
            outcomes = await _outcomes(store)
            assert [o["dedupe_key"] for o in outcomes] == ["outcome:n-crash"]
        finally:
            store.stop()
    asyncio.run(run())


# C4 ---------------------------------------------------------------------

@pytest.mark.parametrize("reason", [
    "tell_row_missing: no delivery proof row (never persisted or pruned)",
    "unproved_after_deadline: no submission proof within 1800s",
], ids=["tell_row_missing", "unproved_after_deadline"])
def test_terminal_reason_filed_undeliverable(reason):
    from thread_delivery_events import _notice_outcome
    row = {"delivered_at": None, "terminal_at": "2026-12-13T00:00:00Z", "terminal_reason": reason}
    assert _notice_outcome(row, {}) == "undeliverable"


# C5 ---------------------------------------------------------------------

def test_reclaim_after_lease_expiry_fires_no_second_callback(clock):
    async def body(store):
        delivered = []

        class _CompletedElsewhere:
            async def deliver_outbound_notice(self, message, *, check_existing=False):
                # The first attempt's completion committed while this reclaim ran.
                await store.submit(lambda conn: (conn.execute(
                    "UPDATE v2_outbound_notices SET delivered_at='2026-12-13T00:00:00Z' WHERE notice_id=?",
                    (message["tell_id"],)), conn.commit()))
                return {"type": "tell.ok", "delivery_status": "delivered", "submission_confirmed": True}

        queue = OutboundNoticeQueue(store, _CompletedElsewhere(), config=_config())

        async def on_delivered(row):
            delivered.append(row["notice_id"])
        queue.register_kind("test", on_delivered=on_delivered)
        await _enqueue(queue, "n-reclaim", age_s=1.0)
        assert await queue.deliver_now("n-reclaim") is True
        assert delivered == []
    _run(body)


def test_adverse_transport_codes_track_terminal_codes_minus_pool_refusals():
    from account_pool_control import POOL_ERRORS
    assert store_routing.ADVERSE_TRANSPORT_CODES == notices_module._TERMINAL_CODES - POOL_ERRORS
