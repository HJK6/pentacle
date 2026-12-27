"""A long-lived task that dies or returns early is logged and alerted once."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from error_adapters import ErrorFact
from feature_task_watch import FeatureTaskWatch, HEARTBEAT

BOOT = "fixture-host:1:boot"


class Sink:
    def __init__(self):
        self.facts = []

    async def error(self, fact):
        assert isinstance(fact, ErrorFact)
        self.facts.append(fact)
        return "nid"


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def _watched(name, coro, *, ledger=None):
    sink = Sink()
    watch = FeatureTaskWatch(sink, boot_id=BOOT, ledger=ledger)
    task = asyncio.create_task(coro, name=name)
    assert watch.watch([task]) == [name]
    return sink, watch, task


@pytest.mark.asyncio
async def test_task_exception_logs_traceback_and_emits_one_fact(caplog):
    async def boom():
        raise RuntimeError("fixture loop failed")

    sink, _, task = await _watched("usage-state-publisher", boom())
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.feature_task_watch"):
        await asyncio.gather(task, return_exceptions=True)
        await _settle()
    [record] = [r for r in caplog.records if "task_died" in r.getMessage()]
    assert record.getMessage() == "subsystem=usage-state-publisher action=task_died"
    assert record.exc_info and record.exc_info[0] is RuntimeError
    assert [(f.family, f.code, f.episode_id, f.condition) for f in sink.facts] == [
        ("daemon_feature", "feature_task_died", BOOT + ":usage-state-publisher", "active")]


@pytest.mark.asyncio
async def test_clean_return_before_shutdown_emits_fact_without_traceback(caplog):
    async def quits():
        return None

    sink, _, task = await _watched("window-schedule", quits())
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.feature_task_watch"):
        await task
        await _settle()
    [record] = [r for r in caplog.records if "task_returned" in r.getMessage()]
    assert record.getMessage() == "subsystem=window-schedule action=task_returned"
    assert not record.exc_info
    assert [f.episode_id for f in sink.facts] == [BOOT + ":window-schedule"]


@pytest.mark.asyncio
async def test_shutdown_cancellation_emits_nothing(caplog):
    await _assert_shutdown_cancellation_emits_nothing(caplog, "outbound-notices")


@pytest.mark.asyncio
async def test_maintenance_shutdown_cancellation_emits_nothing(caplog):
    await _assert_shutdown_cancellation_emits_nothing(caplog, "maintenance")


async def _assert_shutdown_cancellation_emits_nothing(caplog, name):
    sink, watch, task = await _watched(name, asyncio.Event().wait())
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.feature_task_watch"):
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _settle()
        # Once shutdown begins, a task that ends on its own is expected too.
        watch.stop()
        quiet = asyncio.create_task(asyncio.sleep(0), name="nudges")
        watch.watch([quiet])
        await quiet
        await _settle()
    assert sink.facts == []
    assert not [r for r in caplog.records if "task_died" in r.getMessage() or "task_returned" in r.getMessage()]


@pytest.mark.asyncio
async def test_heartbeat_return_on_unavailable_ledger_emits_nothing(caplog):
    async def returns():
        return None

    ledger = SimpleNamespace(available=False)
    sink, _, task = await _watched(HEARTBEAT, returns(), ledger=ledger)
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.feature_task_watch"):
        await task
        await _settle()
    assert sink.facts == []
    [record] = [r for r in caplog.records if "task_returned" in r.getMessage()]
    assert "thread_ledger_unavailable" in record.getMessage() and not record.exc_info

    ledger.available = True
    sink, _, task = await _watched(HEARTBEAT, returns(), ledger=ledger)
    await task
    await _settle()
    assert [f.episode_id for f in sink.facts] == [BOOT + ":" + HEARTBEAT]


@pytest.mark.asyncio
async def test_unlisted_one_shot_task_is_not_watched():
    sink = Sink()
    task = asyncio.create_task(asyncio.sleep(0), name="restart-notice")
    assert FeatureTaskWatch(sink, boot_id=BOOT).watch([task]) == []
    await task
    await _settle()
    assert sink.facts == []
