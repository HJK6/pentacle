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
    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or f"{code}: recipient gone")
        self.code = code


class _RaisingComms:
    def __init__(self, code: str, message: str | None = None) -> None:
        self.code, self.message = code, message

    async def deliver_outbound_notice(self, message: dict, *, check_existing: bool = False) -> dict:
        raise _CodedError(self.code, self.message)


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(notices_module.time, "time", lambda: NOW)
    return NOW


def _run(body):
    async def run():
        store = Store(":memory:")
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="fixture-host")
            await sessions.open("fixture-host", "parent", provider="codex")
            await sessions.open("fixture-host", "child", provider="codex")
            return await body(store)
        finally:
            store.stop()
    return asyncio.run(run())


async def _enqueue(queue, notice_id, *, kind="test", age_s=60.0, source="fixture-host:child",
                   recipient="fixture-host:parent"):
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
        assert outcomes["outcome:n-out"]["recipient_stream_id"] == "fixture-host:child"
        assert outcomes["outcome:n-rep-out"]["recipient_stream_id"] == "fixture-host:parent"
        text = outcomes["outcome:n-out"]["body"]
        for part in ("n-out", "test", "fixture-host:parent", "unproved_after_deadline", "next_action"):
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


@pytest.mark.parametrize("code,message", [
    ("unknown_session", store_routing.RULING_NOT_PENDING),
    ("assistant_ruling_overdue_stale", "overdue ruling notice is no longer current"),
    ("pool_notice_stale", "pool_notice_stale"),
])
def test_supersession_terminal_enqueues_nothing(clock, code, message):
    async def body(store):
        queue = OutboundNoticeQueue(store, _RaisingComms(code, message), config=_config())
        await _enqueue(queue, "n-superseded", age_s=1.0)
        await queue.deliver_now("n-superseded")
        assert (await _row(store, "n-superseded"))["terminal_at"]
        assert await _outcomes(store) == []
    _run(body)


def test_pool_refusal_enqueues_nothing(clock):
    _excluded_terminal_enqueues_nothing({"error_code": "pool_at_cap"})


@pytest.mark.parametrize("disposition", [None, "hold", "drop"])
def test_persisted_suppressed_enqueues_nothing(clock, disposition):
    _excluded_terminal_enqueues_nothing({"assistant_backend_ingress": "persisted_suppressed",
                                         "front_desk_disposition": disposition})


def _excluded_terminal_enqueues_nothing(reply):
    async def body(store):
        queue = OutboundNoticeQueue(store, _ReplyComms(reply), config=_config())
        await _enqueue(queue, "n-excl", age_s=1.0)
        await queue.deliver_now("n-excl")
        assert (await _row(store, "n-excl"))["terminal_at"]
        assert await _outcomes(store) == []
    _run(body)


def test_outcome_transport_refusal_retries_without_recursion(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _RaisingComms("unknown_session"), config=_config())
        await _enqueue(queue, "n-o", kind="delivery_outcome", age_s=1.0)
        await queue.deliver_now("n-o")
        assert not (await _row(store, "n-o"))["terminal_at"]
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
    assert store_routing.ADVERSE_TRANSPORT_CODES == (
        notices_module._TERMINAL_CODES - POOL_ERRORS - store_routing.SUPERSESSION_TRANSPORT_CODES)


# Managed desk copies -----------------------------------------------------

def _managed(tmp_path, notice_age, attempt_age, claims, linked=None):
    from notification_answer_fixture import fixture
    from store_lifecycle_authority import front_desk_spec
    from test_front_desk_digest import HOST, _desk, _iso
    from test_spec_completion_subscription import LANE
    from thread_ledger import ThreadLedger
    from thread_subscription import NOTICE_KIND, _delivery_id, queue_copy
    from types import SimpleNamespace
    from submission_events import EventWatermark
    import time

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, provider, sessions, store):
            queue.config = OutboundNoticeConfig()
            target = f"{HOST}:v2-test"
            generation = sessions.get(target)["session_generation"]
            desk = _desk(store, target, generation)
            store.lifecycle_front_desk = front_desk_spec(desk)
            await ThreadLedger(store, desk).initialize()
            subject = ("tell", f"{HOST}:lead", "tell:fixture-blocker")
            notice_id = _delivery_id(subject[2], json.dumps(list(subject[:2])))
            entry = SimpleNamespace(subject=subject, kind="tell", detail="blocker", text="Synthetic source")

            def admit(conn):
                with conn:
                    queue_copy(conn, entry, (target, generation), "immediate", lane_id=LANE,
                               position=1, event_id=None, resolved=True)
            await store.submit(admit)
            claim = await store.claim_outbound_notice(notice_id, owner=queue.owner, lease_s=30)
            route, body = await comms._route({"stream_id": target, "message": claim["body"]})
            await comms._prepare_answer_input({
                "tell_id": notice_id, "_outbound_notice_kind": NOTICE_KIND,
                "_outbound_notice_id": notice_id, "_notification_answer_generation": generation,
            }, route, body, EventWatermark(target, 0, "reachable"))

            def age_attempt(conn):
                now = time.time()
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET created_at=?,attempts=?,lease_until=0 "
                                 "WHERE notice_id=?", (_iso(now - notice_age), claims, notice_id))
                    conn.execute("UPDATE v2_tell_deliveries SET created_at=? WHERE tell_id=?",
                                 (now - attempt_age, notice_id))
            await store.submit(age_attempt)
            restarted = OutboundNoticeQueue(store, comms, config=queue.config)
            await restarted.drain_once(force=True)
            saved = await store.outbound_notice_for_dedupe(notice_id)
            await restarted.drain_once(force=True)
            outcomes = await _outcomes(store)
            # Only the outcome notice may be pasted; the original is never resent.
            assert all(p.startswith("[pentacle-notice:outcome:") for p in provider.pastes)
            if linked is not None:
                linked.update(stored=await store.get_tell_delivery(notice_id),
                              public=await _public_tell(store, notice_id))
            return saved, outcomes
    return asyncio.run(run())


def test_managed_copy_settles_after_deadline(tmp_path):
    linked = {}
    saved, outcomes = _managed(tmp_path, notice_age=PAST, attempt_age=39, claims=1, linked=linked)
    # The prepared receipt settles with its notice and claims no input.
    reply, delivery = linked["stored"]["reply"], linked["stored"]["delivery"]
    assert (reply["confirmation_status"], reply["confirmation_pending"]) == ("unproved_after_deadline", False)
    assert (reply["action_committed"], delivery["delivery_status"], delivery["submission_attempts"]) == (
        False, "proof_unavailable", 0)
    _assert_settled_readback(linked["public"])
    assert saved["terminal_reason"] == "unproved_after_deadline" and not saved["delivered_at"]
    assert json.loads(saved["metadata"])["attempted_delivery_failure"]["settlement_basis"] == "settle_deadline_passed"
    assert [o["dedupe_key"] for o in outcomes] == [f"outcome:{saved['notice_id']}"]


def test_managed_copy_before_deadline_keeps_rearm(tmp_path):
    saved, outcomes = _managed(tmp_path, notice_age=40, attempt_age=39, claims=1)
    assert saved["terminal_at"] is None and saved["last_error"] == "submission_proof_pending"
    assert outcomes == []


def test_managed_attempt_bound_terminal_enqueues_one_outcome(tmp_path):
    linked = {}
    saved, outcomes = _managed(tmp_path, notice_age=40, attempt_age=39, claims=9, linked=linked)
    assert saved["terminal_reason"] == "submission_proof_unavailable"
    # Not a deadline settlement: the prepared receipt is left as it was.
    assert linked["stored"]["reply"]["confirmation_pending"] is True
    assert [o["dedupe_key"] for o in outcomes] == [f"outcome:{saved['notice_id']}"]


def test_lease_renewed_during_pane_step():
    async def body(store):
        # Timings are scaled up deliberately. The pane step (6 x 0.6s = 3.6s) runs longer than a single
        # lease (3.0s), so the owner keeps its claim ONLY if the renewal task (every lease_s/3 ~= 1.0s)
        # is working -- that is what this test proves. The ~1s of renewal slack dwarfs event-loop
        # scheduling jitter, so it holds on loaded CI runners. (The former 0.1s lease / 0.06s cadence
        # gave only ~33ms of slack and flaked on hosted runners by letting the lease lapse at the tail.)
        rival = OutboundNoticeQueue(store, _PendingComms(), config=_config(lease_s=3.0), owner="rival")
        stolen = []

        class _SlowPane:
            calls = 0

            async def deliver_outbound_notice(self, message, *, check_existing=False):
                self.calls += 1
                for _ in range(6):
                    await asyncio.sleep(0.6)
                    stolen.append(await store.claim_outbound_notice(
                        message["tell_id"], owner=rival.owner, lease_s=0.5, force=True))
                return {"type": "tell.ok", "delivery_status": "delivered", "submission_confirmed": True}

        pane = _SlowPane()
        queue = OutboundNoticeQueue(store, pane, config=_config(lease_s=3.0))
        await _enqueue(queue, "n-slow", age_s=1.0)
        assert await queue.deliver_now("n-slow") is True
        assert stolen == [None] * 6 and pane.calls == 1
        assert (await _row(store, "n-slow"))["delivered_at"]
    _run(body)


# C6 ---------------------------------------------------------------------

def test_audit_outbox_lists_terminal_and_overdue_rows(tmp_path):
    import time
    from test_assistant_composite_addressing import SEAT_A, _run as _harness_run
    from test_thread_brief import OPERATOR
    from test_thread_peer_ingress import setup_filing

    async def journey(h):
        ledger, _ = await setup_filing(h)
        since = notices_module._iso_from_epoch(time.time() - 5)
        queue = OutboundNoticeQueue(h.store, _RaisingComms("unknown_session"), config=_config())
        for notice_id, age in (("n-audit-term", 1.0), ("n-audit-old", PAST), ("n-audit-fresh", 1.0)):
            await queue.enqueue(kind="test", dedupe_key=f"test:{notice_id}", recipient_stream_id=SEAT_A,
                                tell_id=notice_id, body="audit body", source_stream_id=None,
                                created_at=notices_module._iso_from_epoch(time.time() - age))
        await queue.deliver_now("n-audit-term")
        result = await ledger.request("audit", {"outbox": True, "since": since}, OPERATOR)
        terminal = {r["notice_id"]: r for r in result["outbox"]["terminal"]}
        overdue = {r["notice_id"]: r for r in result["outbox"]["overdue"]}
        assert set(terminal) == {"n-audit-term"}
        assert set(overdue) == {"n-audit-old"}
        row = terminal["n-audit-term"]
        assert (row["kind"], row["recipient"], row["attempts"]) == ("test", SEAT_A, 1)
        assert "unknown_session" in row["reason"]
        assert "terminal n-audit-term test to" in result["text"]
        assert "overdue n-audit-old test to" in result["text"]

    _harness_run(tmp_path, journey)


# Standalone tells ---------------------------------------------------------

async def _pending_tell(store, tell_id, *, age_s):
    from comms import payload_digest
    target, body = "fixture-host:parent", f"standalone {tell_id}"
    reply = {"type": "tell.ok", "tell_id": tell_id, "to_stream_id": target,
             "delivery_status": "committed_pending_proof", "submission_confirmed": False,
             "submission_attempts": 1, "do_not_resubmit": True, "proof_state": "pending",
             "action_status": "committed", "action_committed": True,
             "confirmation_pending": True, "confirmation_status": "pending"}
    digest = payload_digest(target, body)
    await store.put_tell_delivery(tell_id, {"payload_digest": digest, "reply": reply,
                                            "delivery": {**reply, "text": body}})
    await store.submit(lambda conn: (conn.execute(
        "UPDATE v2_tell_deliveries SET created_at=? WHERE tell_id=?", (NOW - age_s, tell_id)), conn.commit()))
    return digest


def test_standalone_tell_receipt_settles_after_deadline(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _pending_tell(store, "t-old", age_s=PAST)
        await _pending_tell(store, "t-new", age_s=60.0)
        assert await queue.settle_expired_receipts() == ["t-old"]
        saved = await store.get_tell_delivery("t-old")
        for part in ("reply", "delivery"):
            assert saved[part]["confirmation_status"] == "unproved_after_deadline"
            assert saved[part]["do_not_resubmit"] is True
            assert saved[part]["confirmation_pending"] is False
        assert (await store.get_tell_delivery("t-new"))["reply"]["confirmation_status"] == "pending"
        assert await queue.settle_expired_receipts() == []
    _run(body)


async def _poison_tell(store, tell_id):
    """Pending on the reply but not on the delivery: the writer refuses it."""
    await _pending_tell(store, tell_id, age_s=PAST + 60.0)
    await store.submit(lambda conn: (conn.execute(
        "UPDATE v2_tell_deliveries SET reply=json_set(reply,'$.delivery.delivery_status','delivered') "
        "WHERE tell_id=?", (tell_id,)), conn.commit()))


def test_writer_refused_tells_do_not_starve_later_receipts(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        for index in range(notices_module.NOTICE_MAX_PER_PASS):
            await _poison_tell(store, f"t-poison-{index:02d}")
        await _pending_tell(store, "t-later", age_s=PAST)
        await _pending_send(store, "s-later", age_s=PAST)
        settled = []
        for _ in range(3):
            settled += await queue.settle_expired_receipts()
        assert sorted(settled) == ["send:fixture-host:parent:s-later", "t-later"]
        assert (await store.get_tell_delivery("t-poison-00"))["reply"]["confirmation_status"] == "pending"
    _run(body)


def test_tells_at_the_cap_leave_room_for_sends(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        for index in range(notices_module.NOTICE_MAX_PER_PASS + 1):
            await _pending_tell(store, f"t-cap-{index:02d}", age_s=PAST)
        await _pending_send(store, "s-cap", age_s=PAST)
        first = await queue.settle_expired_receipts()
        assert len(first) == notices_module.NOTICE_MAX_PER_PASS
        assert "send:fixture-host:parent:s-cap" in first
    _run(body)


def test_outbox_settlement_settles_its_linked_tell_row(clock):
    async def body(store):
        comms = _ReplyComms({"type": "tell.ok", "delivery_status": "proof_pending",
                             "submission_confirmed": False, "proof_state": "pending"})
        queue = OutboundNoticeQueue(store, comms, config=_config())
        await _enqueue(queue, "n-linked-row", age_s=PAST)
        await _pending_tell(store, "n-linked-row", age_s=PAST)
        await queue.deliver_now("n-linked-row")
        assert (await _row(store, "n-linked-row"))["terminal_reason"].startswith("unproved_after_deadline")
        saved = await store.get_tell_delivery("n-linked-row")
        for part in ("reply", "delivery"):
            assert saved[part]["confirmation_status"] == "unproved_after_deadline"
            assert saved[part]["confirmation_pending"] is False
            assert saved[part]["do_not_resubmit"] is True
        _assert_settled_readback(await _public_tell(store, "n-linked-row"))
        assert await queue.settle_expired_receipts() == []
    _run(body)


async def _public_tell(store, tell_id):
    """The public readback: the ledger_get RPC behind `agent-orch ledger get`."""
    from ledger import Ledger
    result = await Ledger(store).ledger_get({"tell_id": tell_id})
    assert result["type"] == "ledger_get.ok"
    return result["tell"]


def _assert_settled_readback(tell):
    assert tell["confirmation_status"] == "unproved_after_deadline"
    assert tell["confirmation_pending"] is False and tell["do_not_resubmit"] is True


def test_ledger_get_shows_settled_standalone_tell_and_late_proof(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        digest = await _pending_tell(store, "t-public", age_s=PAST)
        assert (await _public_tell(store, "t-public"))["confirmation_status"] == "pending"
        assert await queue.settle_expired_receipts() == ["t-public"]
        _assert_settled_readback(await _public_tell(store, "t-public"))
        proof = {"proof_state": "proven", "proof_event_id": 11, "proof_event_at": "2026-12-13T00:00:00Z"}
        assert await store.promote_tell_delivery("t-public", digest, proof=proof) is not None
        late = await _public_tell(store, "t-public")
        assert (late["confirmation_status"], late["late_proof"], late["do_not_resubmit"]) == (
            "late_proof", True, True)
    _run(body)


def test_outbox_linked_tell_excluded_from_receipt_pass(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _pending_tell(store, "t-linked", age_s=PAST)
        await _enqueue(queue, "t-linked", age_s=60.0)
        assert await queue.settle_expired_receipts() == []
        assert (await store.get_tell_delivery("t-linked"))["reply"]["confirmation_status"] == "pending"
    _run(body)


def test_receipt_pass_with_no_eligible_row_writes_nothing(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _pending_tell(store, "t-fresh", age_s=60.0)
        before = await store.submit(lambda conn: conn.total_changes)
        assert await queue.settle_expired_receipts() == []
        assert await store.submit(lambda conn: conn.total_changes) == before
    _run(body)


def test_proof_before_settlement_wins(clock):
    _proof_order_against_settlement("proof_first")


def test_proof_after_settlement_recorded_as_late_proof_no_resend(clock):
    _proof_order_against_settlement("settle_first")


def _proof_order_against_settlement(order):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        digest = await _pending_tell(store, "t-race", age_s=PAST)
        proof = {"proof_state": "proven", "proof_event_id": 7, "proof_event_at": "2026-12-13T00:00:00Z"}
        if order == "proof_first":
            assert await store.promote_tell_delivery("t-race", digest, proof=proof) is not None
            assert await queue.settle_expired_receipts() == []
            saved = await store.get_tell_delivery("t-race")
            assert saved["reply"]["delivery_status"] == "delivered"
            assert "late_proof" not in saved["reply"]
        else:
            assert await queue.settle_expired_receipts() == ["t-race"]
            assert await store.promote_tell_delivery("t-race", digest, proof=proof) is not None
            saved = await store.get_tell_delivery("t-race")
            assert saved["reply"]["late_proof"] is True
            assert saved["reply"]["confirmation_status"] == "late_proof"
            assert saved["reply"]["do_not_resubmit"] is True
    _run(body)


def test_outbox_proof_after_settlement_recorded_as_late_proof_no_resend(clock):
    async def body(store):
        comms = _ReplyComms({"type": "tell.ok", "delivery_status": "proof_pending",
                             "submission_confirmed": False, "proof_state": "pending"})
        queue = OutboundNoticeQueue(store, comms, config=_config())
        notice = await _enqueue(queue, "n-late-proof", age_s=PAST)
        digest = await _pending_tell(store, "n-late-proof", age_s=PAST)
        await queue.deliver_now("n-late-proof")
        settled = await _row(store, "n-late-proof")
        assert settled["terminal_reason"].startswith("unproved_after_deadline")
        proof = {"proof_state": "proven", "proof_event_id": 9, "proof_event_at": "2026-12-13T00:00:00Z"}
        assert await store.promote_tell_delivery("n-late-proof", digest, proof=proof) is not None
        row = await _row(store, "n-late-proof")
        assert (row["terminal_at"], row["terminal_reason"], row["delivered_at"]) == (
            settled["terminal_at"], settled["terminal_reason"], None)
        assert json.loads(row["metadata"])["late_proof"]["proof_event_id"] == 9
        tell = await _public_tell(store, "n-late-proof")
        assert (tell["confirmation_status"], tell["late_proof"], tell["do_not_resubmit"]) == (
            "late_proof", True, True)
        assert await queue.deliver_now("n-late-proof") is False
        assert comms.calls == 1 and len(await _outcomes(store)) == 1
        assert notice["notice_id"] == "n-late-proof"
    _run(body)


def test_replaced_recipient_routes_to_current_seat(tmp_path):
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run as _harness_run

    async def journey(h):
        original = {"notice_id": "orig-desk", "kind": "wake", "recipient_stream_id": SEAT_A,
                    "source_stream_id": None, "metadata": "{}", "next_action": "inspect"}

        def outcome(conn):
            with conn:
                return store_routing.enqueue_delivery_outcome_conn(conn, original, "unproved_after_deadline")
        saved = await h.store.submit(outcome)
        assert saved["recipient_stream_id"] == SEAT_A
        await h.move_to_b()
        claimed = await h.store.claim_outbound_notice(saved["notice_id"], owner="fixture", lease_s=30, force=True)
        assert claimed is not None and claimed["recipient_stream_id"] == SEAT_B

    _harness_run(tmp_path, journey, front_desk=True)


def test_closed_sender_outcome_falls_back_to_bound_desk(tmp_path):
    from test_assistant_composite_addressing import SEAT_A, SENDER, _run as run_harness

    async def journey(h):
        await h.store.mark_closed(SENDER.split(":")[0], SENDER.split(":")[1],
                                  closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead",
                                  expected_generation=None)
        original = {"notice_id": "closed-sender", "kind": "test", "recipient_stream_id": SEAT_A,
                    "source_stream_id": SENDER, "metadata": "{}"}
        saved = await h.store.submit(lambda c: store_routing.enqueue_delivery_outcome_conn(
            c, original, "unproved_after_deadline"))
        claimed = await h.store.claim_outbound_notice(saved["notice_id"], owner="fixture", lease_s=30, force=True)
        assert claimed["recipient_stream_id"] == SEAT_A
        assert json.loads(claimed["metadata"])["original_target"] == SENDER

    run_harness(tmp_path, journey, front_desk=True)


def test_outcome_to_closed_sender_waits_without_desk(clock):
    async def body(store):
        await store.mark_closed("fixture-host", "child", closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead",
                                expected_generation=None)
        queue = OutboundNoticeQueue(store, _RaisingComms("unknown_session"), config=_config())
        await _enqueue(queue, "n-closed", age_s=1.0)
        await queue.deliver_now("n-closed")
        [outcome] = await _outcomes(store)
        transport = _ReplyComms({"delivery_status": "delivered"})
        queue.comms = transport
        assert not await queue.deliver_now(outcome["notice_id"])
        [waiting] = await _outcomes(store)
        assert not waiting["terminal_at"] and not waiting["lease_owner"]
        assert waiting["next_attempt_at"] > NOW and not transport.calls
    _run(body)


def test_notification_answer_keeps_its_bound_before_the_deadline(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _enqueue(queue, "n-answer", kind="notification_answer", age_s=PAST)
        await queue.deliver_now("n-answer")
        assert (await _row(store, "n-answer"))["terminal_reason"] == "unconfirmed_after_bound"
    _run(body)


def test_closed_recipient_negative_keeps_retry_budget_terminal(clock):
    async def body(store):
        await store.mark_closed("fixture-host", "parent", closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead",
                                expected_generation=None)
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _enqueue(queue, "n-neg", age_s=PAST)
        await queue.deliver_now("n-neg")
        assert (await _row(store, "n-neg"))["terminal_reason"].startswith("retry_budget_exhausted:")
    _run(body)


# Standalone sends ---------------------------------------------------------

def _send_run(body):
    async def run():
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(f"{tmp}/sessions.db")
            store.start()
            try:
                return await body(store)
            finally:
                store.stop()
    return asyncio.run(run())


async def _pending_send(store, request, *, age_s):
    import time
    await store.append_send_receipt(
        to_stream_id="fixture-host:parent", request_id=request, receipt_id=f"r-{request}", state="accepted",
        wire_text="send body", display_text="send body", attachments=[], delivery="committed_pending_proof",
        submission_confirmed=False, reason="submit_unconfirmed", attempts=1,
        created_at=notices_module._iso_from_epoch(time.time() - age_s))


async def _send_rows(store, request):
    return await store.submit(lambda conn: conn.execute(
        "SELECT COUNT(*) FROM v2_send_receipts WHERE request_id=?", (request,)).fetchone()[0])


def test_standalone_send_receipt_settles_after_deadline():
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _pending_send(store, "s-old", age_s=PAST)
        await _pending_send(store, "s-new", age_s=60.0)
        assert await queue.settle_expired_receipts() == ["send:fixture-host:parent:s-old"]
        receipt = await store.get_send_receipt("fixture-host:parent", "s-old")
        assert (receipt["state"], receipt["delivery"], receipt["receipt_id"], receipt["attempts"]) == (
            "accepted", "unproved_after_deadline", "r-s-old", 1)
        assert receipt["confirmation_status"] == "unproved_after_deadline"
        assert receipt["confirmation_pending"] is False and receipt["do_not_resubmit"] is True
        assert receipt["submission_confirmed"] is False
        assert (await store.get_send_receipt("fixture-host:parent", "s-new"))["delivery"] == "committed_pending_proof"
        rows = await _send_rows(store, "s-old")
        assert await queue.settle_expired_receipts() == []
        assert await _send_rows(store, "s-old") == rows == 2
    _send_run(body)


def test_send_proof_before_settlement_wins():
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await _pending_send(store, "s-proved", age_s=PAST)
        await store.append_send_receipt(
            to_stream_id="fixture-host:parent", request_id="s-proved", receipt_id="r-s-proved", state="landed",
            wire_text="send body", display_text="send body", attachments=[], delivery="landed",
            submission_confirmed=True, attempts=1)
        assert await queue.settle_expired_receipts() == []
        assert (await store.get_send_receipt("fixture-host:parent", "s-proved"))["delivery"] == "landed"
    _send_run(body)


@pytest.mark.parametrize("awaiter", [False, True], ids=["no_awaiter", "awaiter"])
def test_report_notice_open_generation_settles_with_and_without_awaiter(awaiter):
    import time
    from ledger import Ledger, child_report_ready_tell_id

    async def run():
        store = Store(":memory:")
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="fixture-host")
            await sessions.open("fixture-host", "parent", provider="shell")
            await sessions.open("fixture-host", "child", provider="shell", parent_stream_id="fixture-host:parent")
            comms = _PendingComms()
            queue = OutboundNoticeQueue(store, comms, config=_config())
            ledger = Ledger(store, sessions=sessions, comms=comms, outbound=queue)
            if awaiter:
                assert (await store.register_awaiter("fixture-host:child", 7))["outcome"] == "pending"
            row = await store.put_report({
                "report_id": "report-settle", "from_stream_id": "fixture-host:child", "to_stream_id": "fixture-host:parent",
                "msg_id": 7, "status": "done", "summary": "finished", "findings": [], "no_findings": True,
                "next_action": "none", "ingested_at": "2026-12-13T00:00:00Z",
            }, routing_snapshot=await ledger._report_routing_snapshot("fixture-host:child"))
            await ledger._announce_child_report_ready(row)
            notice_id = child_report_ready_tell_id("report-settle")
            await store.submit(lambda conn: (conn.execute(
                "UPDATE v2_outbound_notices SET created_at=? WHERE notice_id=?",
                (notices_module._iso_from_epoch(time.time() - PAST), notice_id)), conn.commit()))
            await queue.deliver_now(notice_id)
            settled = await _row(store, notice_id)
            assert settled["terminal_reason"].startswith("unproved_after_deadline")
            assert settled["tell_id"] == notice_id
            [outcome] = await _outcomes(store)
            assert outcome["recipient_stream_id"] == "fixture-host:parent"
        finally:
            store.stop()

    asyncio.run(run())


def test_undeliverable_blocked_request_reaches_the_member_once(tmp_path):
    """Deterministic fixture: the lead closes after admission and before the first claim."""
    from test_assistant_composite_addressing import SEAT_B, SENDER, _run as _harness_run
    from test_thread_brief import OPERATOR
    from test_thread_peer_ingress import _bind_lane_lead, setup_filing

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("setting.set", {"name": "thread.delivery.request.enabled", "value": "on"}, OPERATOR)
        await ledger.request("request", {"words": "Blocked on the fixture", "blocked": True,
                                         "request_id": "blocked-1"}, h.peer())
        carriers = await h.store.submit(lambda conn: [dict(r) for r in conn.execute(
            "SELECT * FROM v2_outbound_notices WHERE kind='thread_delivery'")])
        [carrier] = [c for c in carriers if c["recipient_stream_id"] == SEAT_B]
        assert json.loads(carrier["metadata"])["thread_subject"][1] == SENDER
        host, name = SEAT_B.split(":", 1)
        await h.store.mark_closed(host, name, closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead",
                                  expected_generation=h.gen[SEAT_B])
        queue = OutboundNoticeQueue(h.store, h.comms)
        await queue.deliver_now(carrier["notice_id"])
        ended = await _row(h.store, carrier["notice_id"])
        assert ended["terminal_at"] and json.loads(ended["metadata"])["terminal_transport_code"] == "unknown_session"
        [outcome] = await _outcomes(h.store)
        assert outcome["notice_id"] == f"outcome:{carrier['notice_id']}"
        assert outcome["recipient_stream_id"] == SENDER

    _harness_run(tmp_path, journey, front_desk=True)


def test_existing_outcome_with_other_payload_keeps_the_terminal(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _RaisingComms("unknown_session"), config=_config())
        await _enqueue(queue, "n-dupe", age_s=1.0)
        await queue.enqueue(kind="delivery_outcome", dedupe_key="outcome:n-dupe", recipient_stream_id="fixture-host:child",
                            tell_id="outcome:n-dupe", body="earlier outcome")
        await queue.deliver_now("n-dupe")
        assert (await _row(store, "n-dupe"))["terminal_at"]
        assert [o["notice_id"] for o in await _outcomes(store)] == ["outcome:n-dupe"]
    _run(body)


def test_losing_terminal_fires_no_terminal_callback(clock):
    async def body(store):
        fired = []

        class _LostLease:
            async def deliver_outbound_notice(self, message, *, check_existing=False):
                # Another owner reclaimed and finished the row while this attempt ran.
                await store.submit(lambda conn: (conn.execute(
                    "UPDATE v2_outbound_notices SET lease_owner='other' WHERE notice_id=?",
                    (message["tell_id"],)), conn.commit()))
                raise _CodedError("unknown_session")

        queue = OutboundNoticeQueue(store, _LostLease(), config=_config())

        async def on_terminal(row, reason, next_action):
            fired.append(row["notice_id"])
        queue.register_kind("test", on_terminal=on_terminal)
        await _enqueue(queue, "n-lost", age_s=1.0)
        await queue.deliver_now("n-lost")
        assert (await _row(store, "n-lost"))["terminal_at"] is None
        assert fired == [] and await _outcomes(store) == []
    _run(body)


@pytest.mark.parametrize("kind", ["image", "attachment"])
def test_standalone_non_text_send_settles_after_deadline(kind):
    async def body(store):
        import time
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        attachments = [{"name": "a.png", "media_type": "image/png", "bytes": 3}]
        await store.append_send_receipt(
            to_stream_id="fixture-host:parent", request_id="s-img", receipt_id="r-s-img", state="accepted",
            wire_text="see attached", display_text="see attached" if kind == "attachment" else "",
            attachments=attachments, delivery="committed_pending_proof", submission_confirmed=False,
            reason="submit_unconfirmed", attempts=1, content_kind=kind if kind == "image" else None,
            created_at=notices_module._iso_from_epoch(time.time() - PAST))
        assert await queue.settle_expired_receipts() == ["send:fixture-host:parent:s-img"]
        receipt = await store.get_send_receipt("fixture-host:parent", "s-img")
        assert receipt["delivery"] == "unproved_after_deadline" and receipt["do_not_resubmit"] is True
        assert await queue.settle_expired_receipts() == []
    _send_run(body)


def test_bare_send_admission_does_not_settle():
    async def body(store):
        import time
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        await store.append_send_receipt(
            to_stream_id="fixture-host:parent", request_id="s-admit", receipt_id="r-s-admit", state="accepted",
            wire_text="claimed", display_text="claimed", attachments=[], delivery="accepted",
            submission_confirmed=False, attempts=0,
            created_at=notices_module._iso_from_epoch(time.time() - PAST))
        assert await queue.settle_expired_receipts() == []
        assert (await store.get_send_receipt("fixture-host:parent", "s-admit"))["delivery"] != "unproved_after_deadline"
    _send_run(body)


def test_linked_tell_proved_just_before_expiry_keeps_delivered_path(clock):
    async def body(store):
        class _ProvedMeanwhile:
            async def deliver_outbound_notice(self, message, *, check_existing=False):
                from comms import payload_digest
                reply = {"tell_id": message["tell_id"], "delivery_status": "delivered", "submission_confirmed": True}
                await store.put_tell_delivery(message["tell_id"], {
                    "payload_digest": payload_digest("fixture-host:parent", "x"), "reply": reply, "delivery": reply})
                return {"type": "tell.ok", "delivery_status": "proof_pending", "submission_confirmed": False,
                        "proof_state": "pending"}

        queue = OutboundNoticeQueue(store, _ProvedMeanwhile(), config=_config())
        await _enqueue(queue, "n-raced", age_s=PAST)
        assert await queue.deliver_now("n-raced") is False
        row = await _row(store, "n-raced")
        assert row["terminal_at"] is None and row["lease_owner"] is None
        assert await _outcomes(store) == []
    _run(body)


# Settlement between the paste and the prepared finalize -------------------

@pytest.mark.parametrize("echo", [False, True], ids=["no_echo", "confirmed_echo"])
def test_settlement_before_prepared_finalize_is_kept(monkeypatch, echo):
    import time
    import comms as comms_module
    from test_tell_late_proof_controls import setup

    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_POLL_S", 0.001)

    async def run():
        store, _, comms, tmux, request = await setup()
        tmux.append_on_paste = echo
        tell_id = request["tell_id"]
        queue = OutboundNoticeQueue(store, comms, config=_config())
        promote, swept = store.promote_tell_delivery, []

        async def settle_first(*args, **kwargs):
            if kwargs.get("prepared_result") is not None and not swept:
                await store.submit(lambda conn: (conn.execute(
                    "UPDATE v2_tell_deliveries SET created_at=? WHERE tell_id=?",
                    (time.time() - PAST, tell_id)), conn.commit()))
                swept.append(await queue.settle_expired_receipts())
            return await promote(*args, **kwargs)
        store.promote_tell_delivery = settle_first
        try:
            await comms.tell(request)
            assert swept == [[tell_id]] and len(tmux.pastes) == 1
            tell = await _public_tell(store, tell_id)
            assert tell["confirmation_pending"] is False and tell["do_not_resubmit"] is True
            if echo:
                assert (tell["confirmation_status"], tell["late_proof"]) == ("late_proof", True)
            else:
                assert tell["confirmation_status"] == "unproved_after_deadline" and "late_proof" not in tell
            assert (await store.get_tell_delivery(tell_id))["reply"]["settled_unproved_at"]
            assert await queue.settle_expired_receipts() == []
            assert len(tmux.pastes) == 1
        finally:
            store.stop()
    asyncio.run(run())


def test_ledger_get_keeps_explicit_zero_submission_attempts(clock):
    async def body(store):
        await _pending_tell(store, "t-prepared", age_s=60.0)
        await store.submit(lambda conn: (conn.execute(
            "UPDATE v2_tell_deliveries SET reply=json_set(reply,'$.reply.submission_attempts',0,"
            "'$.delivery.submission_attempts',0,'$.delivery.delivery_status','proof_unavailable') "
            "WHERE tell_id='t-prepared'"), conn.commit()))
        assert (await _public_tell(store, "t-prepared"))["submission_attempts"] == 0
    _run(body)


def test_replayed_put_keeps_the_settled_row(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        digest = await _pending_tell(store, "t-replay", age_s=PAST)
        assert await queue.settle_expired_receipts() == ["t-replay"]
        pending = {"tell_id": "t-replay", "delivery_status": "committed_pending_proof",
                   "confirmation_status": "pending", "confirmation_pending": True}
        await store.put_tell_delivery("t-replay", {"payload_digest": digest, "reply": dict(pending),
                                                   "delivery": dict(pending)})
        _assert_settled_readback(await _public_tell(store, "t-replay"))
        assert await queue.settle_expired_receipts() == []
    _run(body)


def test_no_input_mark_keeps_the_settled_preparation(clock):
    async def body(store):
        queue = OutboundNoticeQueue(store, _PendingComms(), config=_config())
        digest = await _pending_tell(store, "t-no-input", age_s=PAST)
        await store.submit(lambda conn: (conn.execute(
            "UPDATE v2_tell_deliveries SET reply=json_set(reply,'$.delivery.delivery_status','proof_unavailable',"
            "'$.delivery.submission_attempts',0,'$.delivery.front_desk_attachment',json('{\"batch_ids\":[]}')) "
            "WHERE tell_id='t-no-input'"), conn.commit()))
        assert await queue.settle_expired_receipts() == ["t-no-input"]
        assert await store.promote_tell_delivery("t-no-input", digest, transport_not_started=True)
        saved = await store.get_tell_delivery("t-no-input")
        assert saved["delivery"]["front_desk_no_input"] is True and saved["reply"]["settled_unproved_at"]
        _assert_settled_readback(await _public_tell(store, "t-no-input"))
    _run(body)


@pytest.mark.parametrize("stored,verified,expected", [
    ("unproved_after_deadline", False, "unproved_after_deadline"),
    ("unproved_after_deadline", True, "late_proof"),
    ("late_proof", False, "late_proof"),
    ("late_proof", True, "late_proof"),
])
def test_settled_row_rule_for_every_write(stored, verified, expected):
    from store import _tell_settlement, _write_tell_envelope
    prior = {"reply": {"confirmation_status": stored, "settled_unproved_at": "2026-12-13T00:00:00Z"},
             "delivery": {"confirmation_status": stored}}
    written = {"reply": {"confirmation_status": "pending", "confirmation_pending": True},
               "delivery": {"confirmation_status": "confirmed", "confirmation_pending": False}}
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE v2_tell_deliveries (tell_id TEXT, reply TEXT)")
    conn.execute("CREATE TABLE v2_outbound_notices (tell_id TEXT, terminal_reason TEXT, delivered_at TEXT, "
                 "metadata TEXT)")
    conn.execute("INSERT INTO v2_tell_deliveries VALUES ('t', '{}')")
    _write_tell_envelope(conn, "t", written, _tell_settlement(prior), verified=verified)
    saved = json.loads(conn.execute("SELECT reply FROM v2_tell_deliveries").fetchone()[0])
    for part in ("reply", "delivery"):
        assert (saved[part]["confirmation_status"], saved[part]["confirmation_pending"],
                saved[part]["do_not_resubmit"]) == (expected, False, True)
        assert saved[part].get("late_proof", False) is (expected == "late_proof")
    assert saved["reply"]["settled_unproved_at"] == "2026-12-13T00:00:00Z"
