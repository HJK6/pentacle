"""Feature reader deadlines preserve the schedule and consent poll outcomes."""

from datetime import timedelta

import pytest

from store import FeatureReadTimeout
from test_consent_push import PROJECT
from test_poll_reads_feature_reader import (
    EXPIRE_STEP,
    PUSH_STEP,
    consent_rows,
    consent_scenario,
    consent_world,
    push_sends,
    run_passes,
    run_ticks,
    schedule_rows,
    schedule_world,
    writer_calls,
)
from test_recurring_schedule import OCCURRENCE
from test_store_reader import record_calls
from test_window_schedule_contract import run


def test_recurring_schedule_retries_after_a_feature_read_timeout(tmp_path, monkeypatch):
    store, _, surface = schedule_world(tmp_path, "recurring")
    try:
        before = schedule_rows(store)
        now = OCCURRENCE + timedelta(seconds=5)

        async def timeout(fn, **kwargs):
            raise FeatureReadTimeout("reader deadline")

        with monkeypatch.context() as patch:
            patch.setattr(store, "read_feature", timeout)
            assert run(surface.materialise_due_recurring(now=now)) == 0
            assert schedule_rows(store) == before
        assert run(surface.materialise_due_recurring(now=now)) == 1
        assert schedule_rows(store)["recurring"] != before["recurring"]
    finally:
        store.stop()


def test_one_shot_schedule_retries_after_a_feature_read_timeout(tmp_path, monkeypatch):
    store, spawn, surface = schedule_world(tmp_path, "schedule")
    try:
        read = store.read_feature
        due_passes = []

        async def timeout_once(fn, **kwargs):
            if fn.__qualname__ == "WindowSchedule.run_forever.<locals>.due":
                due_passes.append(len(spawn.calls))
                if len(due_passes) == 1:
                    raise FeatureReadTimeout("reader deadline")
            return await read(fn, **kwargs)

        monkeypatch.setattr(store, "read_feature", timeout_once)
        run_passes(monkeypatch, surface, 2)
        assert due_passes == [0, 0]
        assert len(spawn.calls) == 1
    finally:
        store.stop()


@pytest.mark.parametrize(("kind", "probe", "step"), [
    ("challenge", "consent_expire_probe", EXPIRE_STEP),
    ("push", "consent_push_due_probe", PUSH_STEP),
])
def test_consent_probe_timeout_runs_its_writer(tmp_path, monkeypatch, kind, probe, step):
    monkeypatch.setenv("EXPO_PROJECT_ID", PROJECT)

    async def check(env):
        await consent_world(env, tmp_path, kind)
        seen, sent = record_calls(monkeypatch), push_sends(monkeypatch)

        async def timeout(fn, **kwargs):
            if fn.__name__ == probe:
                raise FeatureReadTimeout("reader deadline")
            return False

        monkeypatch.setattr(env.store, "read_feature", timeout)
        await run_ticks(env, monkeypatch, 1)
        assert step in await writer_calls(env.store, seen)
        if kind == "challenge":
            assert ("expired",) in (await consent_rows(env.store))["v2_consent_challenges"]
        else:
            assert len(sent) == 1

    consent_scenario(tmp_path, check)
