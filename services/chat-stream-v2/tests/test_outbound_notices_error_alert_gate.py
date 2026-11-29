"""The error-alert reconcile pass runs on its own cadence inside drain_once."""

from __future__ import annotations

import asyncio

from outbound_notices import ERROR_ALERT_RECONCILE_INTERVAL_S, OutboundNoticeConfig, OutboundNoticeQueue
from store import Store


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Counter:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    async def _count(self) -> None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("boom")

    reconcile = tick = _count


class _Finisher:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    async def reconcile_pass(self, now=None) -> None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("boom")


class _Alerts(_Counter):
    """Mirrors ErrorAlerts.reconcile, which runs the finisher pass first."""

    def __init__(self, *, fail: bool = False, finisher_fail: bool = False) -> None:
        super().__init__(fail=fail)
        self.finisher = _Finisher(fail=finisher_fail)

    async def reconcile(self) -> None:
        try:
            await self.finisher.reconcile_pass()
        except Exception:
            pass
        await self._count()


class _EmptyStore:
    async def list_outbound_notice_ids(self, **_kwargs) -> list[str]:
        return []


def _queue(*, fail: bool = False, finisher_fail: bool = False, store=None, comms=None):
    queue = OutboundNoticeQueue(store or _EmptyStore(), comms, owner="test",
                                config=OutboundNoticeConfig(lease_s=0.1, max_attempts=3))
    clock = _Clock()
    queue.monotonic = clock
    queue.error_alerts = _Alerts(fail=fail, finisher_fail=finisher_fail)
    queue.front_desk_digest = _Counter()
    queue.external_work = _Counter()
    queue.owed = [_Counter()]
    return queue, clock


def _drain_at(queue, clock, offsets, **kwargs) -> None:
    async def run() -> None:
        start = clock.now
        for offset in offsets:
            clock.now = start + offset
            await queue.drain_once(**kwargs)

    asyncio.run(run())


def test_first_drain_reconciles() -> None:
    queue, clock = _queue()
    _drain_at(queue, clock, [0.0])
    assert queue.error_alerts.calls == 1


def test_drains_inside_interval_skip_reconcile() -> None:
    queue, clock = _queue()
    _drain_at(queue, clock, [0.0, 5.0, 10.0, ERROR_ALERT_RECONCILE_INTERVAL_S - 0.001])
    assert queue.error_alerts.calls == 1


def test_first_drain_at_or_after_interval_reconciles() -> None:
    interval = ERROR_ALERT_RECONCILE_INTERVAL_S
    queue, clock = _queue()
    _drain_at(queue, clock, [0.0, interval, interval + 5.0, 2 * interval - 0.001, 2 * interval + 3.0])
    assert queue.error_alerts.calls == 3


def test_other_drain_work_runs_every_drain() -> None:
    queue, clock = _queue()
    _drain_at(queue, clock, [0.0, 5.0, 10.0, 15.0])
    assert queue.error_alerts.calls == 1
    assert queue.front_desk_digest.calls == 4
    assert queue.external_work.calls == 4
    assert queue.owed[0].calls == 4


def test_forced_drain_bypasses_gate() -> None:
    queue, clock = _queue()
    _drain_at(queue, clock, [0.0, 1.0, 2.0], force=True)
    assert queue.error_alerts.calls == 3


def test_failed_reconcile_waits_for_next_interval() -> None:
    queue, clock = _queue(fail=True)
    _drain_at(queue, clock, [0.0, 5.0, ERROR_ALERT_RECONCILE_INTERVAL_S])
    assert queue.error_alerts.calls == 2
    assert queue.front_desk_digest.calls == 3


def test_finisher_pass_runs_once_every_drain() -> None:
    # Gated drains run it directly; reconcile drains run it inside reconcile.
    queue, clock = _queue()
    _drain_at(queue, clock, [0.0, 5.0, 10.0, ERROR_ALERT_RECONCILE_INTERVAL_S])
    assert queue.error_alerts.calls == 2
    assert queue.error_alerts.finisher.calls == 4


def test_forced_drain_runs_finisher_pass_once() -> None:
    queue, clock = _queue()
    _drain_at(queue, clock, [0.0, 1.0], force=True)
    assert queue.error_alerts.calls == 2
    assert queue.error_alerts.finisher.calls == 2


def test_failed_finisher_pass_on_gated_drain_does_not_stop_drain() -> None:
    queue, clock = _queue(finisher_fail=True)
    _drain_at(queue, clock, [0.0, 5.0, 10.0])
    assert queue.error_alerts.calls == 1
    assert queue.error_alerts.finisher.calls == 3
    assert queue.front_desk_digest.calls == 3
    assert queue.owed[0].calls == 3


class _DeliveringComms:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def deliver_outbound_notice(self, message: dict, *, check_existing: bool = False) -> dict:
        self.calls.append(dict(message))
        return {
            "type": "tell.ok",
            "delivery_status": "delivered",
            "submission_confirmed": True,
            "delivery_ack_at": "2026-08-12T00:00:00Z",
        }


def test_gated_drain_still_claims_and_delivers_due_notice() -> None:
    async def run() -> None:
        store = Store(":memory:")
        store.start()
        try:
            comms = _DeliveringComms()
            queue, clock = _queue(store=store, comms=comms)
            assert await queue.drain_once() == 0
            await queue.enqueue(
                kind="test",
                dedupe_key="test:notice-1",
                recipient_stream_id="hosta:parent",
                tell_id="notice-1",
                body="durable body",
                source_stream_id="hosta:child",
            )
            clock.now += 5.0
            assert await queue.drain_once() == 1
            assert queue.error_alerts.calls == 1
            assert [message["tell_id"] for message in comms.calls] == ["notice-1"]
        finally:
            store.stop()

    asyncio.run(run())
