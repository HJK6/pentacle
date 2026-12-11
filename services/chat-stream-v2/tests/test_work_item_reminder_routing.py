"""Item reminders through the lane sweep, notice queue and recipient input."""
import time

import pytest

from test_operator_wait_blocked_idle import FD, seed_blocked, timestamp, tracking_clock
from test_work_item_tracking import REPEAT_SECONDS, dispatch, instance, isolated_config, notices
from test_work_lane_alert_sink import adopt


LEAD = "fixture:v2-lead"


def record_recipient_input(s, monkeypatch):
    inputs = []

    async def paste(name, text):
        target = f"fixture:{name}"
        row = await s.store.fetch_session("fixture", name)
        await s.store.append_session_event(target, {
            "stream_id": target, "host": "fixture", "provider": "codex", "session_name": name,
            "session_id": row["session_generation"], "timestamp": timestamp(time.time()),
            "kind": "USER", "text": text,
        }, identity="tracking-test:" + text, limit=500)
        inputs.append((target, text))

    monkeypatch.setattr(s.provider, "paste", paste)
    return inputs


async def sweep(s, clock):
    await s.store.reconcile_work_lane_episodes(None, now_iso=timestamp(clock[0]), question_specs=frozenset())


@pytest.mark.asyncio
async def test_qualified_bound_lead_gets_initial_reminder(tmp_path, monkeypatch, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        await seed_blocked(s, tracking_clock[0])
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        assert [recipient for recipient, _ in inputs] == [LEAD]


@pytest.mark.asyncio
async def test_repeat_text_preserves_first_delivery(tmp_path, monkeypatch, tracking_clock):
    monkeypatch.setattr("store_routing._routing_iso_now", lambda: timestamp(tracking_clock[0]))
    async with instance(tmp_path) as s:
        await adopt(s, kind="behind")
        await seed_blocked(s, tracking_clock[0])
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        first, = await notices(s)
        tracking_clock[0] += REPEAT_SECONDS + 1
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        _, repeat = await notices(s)
        assert repeat["recipient_stream_id"] == FD
        assert f"repeat 1, first sent {first['delivered_at']}" in repeat["body"]


@pytest.mark.asyncio
async def test_fourth_repeat_copies_desk_once_with_lead_name(tmp_path, monkeypatch, tracking_clock):
    monkeypatch.setattr("store_routing._routing_iso_now", lambda: timestamp(tracking_clock[0]))
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        await seed_blocked(s, tracking_clock[0])
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        for _ in range(3):
            tracking_clock[0] += REPEAT_SECONDS + 1
            await sweep(s, tracking_clock)
            assert await dispatch(s) == 1
        tracking_clock[0] += REPEAT_SECONDS + 1
        await sweep(s, tracking_clock)
        lead_deliveries = await dispatch(s)
        await sweep(s, tracking_clock)
        assert lead_deliveries + await dispatch(s) == 2
        assert [recipient for recipient, _ in inputs] == [LEAD] * 5 + [FD]
        assert LEAD in inputs[-1][1]
        assert "repeat 4, first sent " in inputs[-1][1]
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0
        # The stock counts tool counts every delivered reminder once, the :desk escalation as its own notice.
        from pathlib import Path

        query = (Path(__file__).resolve().parents[1] / "tools/work_tracking_counts.sql").read_text()
        counted = await s.store.submit(lambda conn: sum(row[-1] for row in conn.execute(query) if row[0] == "alert"))
        rows = await notices(s)
        desk_copies = [row for row in rows if row["notice_id"].endswith(":desk")]
        assert len(desk_copies) == 1 and desk_copies[0]["delivered_at"]
        assert counted == len(rows) == 6


@pytest.mark.asyncio
async def test_stale_recipient_is_rejected_between_claim_and_input(tmp_path, monkeypatch, tracking_clock):
    async with instance(tmp_path) as s:
        lane = await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        await seed_blocked(s, tracking_clock[0])
        await sweep(s, tracking_clock)
        (pending,) = await notices(s)
        claimed = await s.store.claim_outbound_notice(pending["notice_id"], owner=s.queue.owner,
                                                      lease_s=s.queue.config.lease_s, force=True)
        assert claimed["recipient_stream_id"] == LEAD
        await s.store.apply_work_lane_operation(
            stream_id="fixture:assistant", request_id="remove-lead", operation="set_lead", lane_id=lane["lane_id"],
            expected_lane_version=lane["version"], payload={"lead": None}, actor_stream_id=FD,
            actor_generation=s.origin["session_generation"], binding_name=s.composite.config.name,
            env_binding=s.composite._env_binding(),
        )
        assert await s.queue._deliver_claimed(claimed) == "retry"
        assert inputs == []
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        assert [recipient for recipient, _ in inputs] == [FD]
