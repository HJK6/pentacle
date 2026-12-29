"""A busy account check has not admitted a one-time schedule."""
import asyncio

import pytest

from sessions import VerbError
from test_account_schedule_journey import SPEC, cap_fixture_pool, fixture


@pytest.mark.parametrize("outcome", [
    "ready", "capped", "still_busy", "uncertain", "denied", "owner_changed", "recurring", "no_retry", "held",
])
def test_schedule_busy_pool_retries_only_proven_non_admission(tmp_path, monkeypatch, outcome):
    async def run():
        store, runtime, pane, ctl, surface, message = await fixture(tmp_path)
        try:
            await cap_fixture_pool(runtime, pct=0)
            args = dict(target_host="localhost", provider="codex", account="spare", model="gpt-6.2-sol",
                        effort="high", spec_ids=[SPEC], initial_prompt="native user prompt",
                        objective="Check scheduled admission")
            if outcome == "recurring":
                created = await surface.recurring_create(message(
                    "schedule.recurring.create", name="busy", every="daily", at_time="00:00",
                    timezone="UTC", parent="none", **args))
                run = await surface.recurring_run(message(
                    "schedule.recurring.run", recurring_id=created["recurring"]["recurring_id"]))
                sid = run["schedule_id"]
            else:
                saved = await surface.schedule_insert(message(
                    "schedule.insert", fires_at_utc="2099-01-01T00:00:00Z", **args))
                sid = saved["schedule"]["schedule_id"]
            spawn = ctl.spawn
            keys = []

            async def check(msg, host):
                keys.append((msg["request_id"], msg["idempotency_key"]))
                if len(keys) == 1 or outcome == "still_busy":
                    if outcome == "capped":
                        await cap_fixture_pool(runtime, revision=1)
                    if outcome == "owner_changed":
                        await store.open_session("localhost", "lead", session_generation="other")
                    if outcome == "denied":
                        raise VerbError("account_pool_blocked")
                    if outcome == "held":
                        monkeypatch.setattr("window_schedule.schedule_holds", lambda *_: ["question_pending"])
                    raise VerbError("account_pool_busy", retryable=outcome != "no_retry",
                                    action_committed=outcome == "uncertain")
                return await spawn(msg, host)

            monkeypatch.setattr(ctl, "spawn", check)
            if outcome == "ready":
                await surface._fire_schedule(sid)
                assert (await surface._schedule_target(sid))["state"] == "fired"
                assert pane.launches == 1
            else:
                with pytest.raises(VerbError) as failed:
                    await surface._fire_schedule(sid)
                assert failed.value.extra["spawn"]["error_code"] == {
                    "capped": "account_pool_cap_reached", "denied": "account_pool_blocked",
                    "owner_changed": "stale_owner_generation"}.get(outcome, "account_pool_busy")
                assert not pane.launches
            assert len(keys) == (2 if outcome in {"ready", "capped", "still_busy"} else 1)
            assert len(set(keys)) == 1
        finally:
            await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
            store.stop()
    asyncio.run(run())
