"""The upgraded daemon preserves legacy rows while retiring their notices."""
import sqlite3

import pytest

from error_adapters import ErrorFact
from store_work_lane_episodes import LaneEpisodeFact, ensure_work_lane_episodes_schema
from test_error_alerts import subject


def test_check_widened_for_estimate_missing_is_rewidened():
    # R8: a database already carrying the estimate_missing CHECK must accept lead_lost.
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE v2_work_lane_episodes (
        episode_id TEXT PRIMARY KEY, lane_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('completed','stale','estimate_missing')),
        sequence INTEGER NOT NULL CHECK(sequence >= 1), opened_at TEXT NOT NULL, cleared_at TEXT,
        emitted_ref TEXT, fact_json TEXT NOT NULL, UNIQUE(lane_id,kind,sequence))""")
    conn.execute("INSERT INTO v2_work_lane_episodes VALUES ('l:stale:1','l','stale',1,'t',NULL,'ref','{}')")
    ensure_work_lane_episodes_schema(conn)
    conn.execute("INSERT INTO v2_work_lane_episodes VALUES ('l:lead_lost:1','l','lead_lost',1,'t',NULL,NULL,'{}')")
    assert conn.execute("SELECT emitted_ref FROM v2_work_lane_episodes WHERE kind='stale'").fetchone() == ("ref",)
    ensure_work_lane_episodes_schema(conn)  # idempotent
    assert LaneEpisodeFact("l", "lead_lost", "l:lead_lost:1", "t").code == "lane_lead_lost"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stale", "lead_lost"])
async def test_held_fact_is_cancelled_before_enqueue(subject, kind):
    identity = f"fixture:{kind}:1"
    code = "lane_" + kind
    notification = await subject.service.emit(
        ErrorFact("work_lane.v1", code, identity), principal="system:work-lanes")
    fact = await subject.notify._db.call("error_get", notification)
    assert fact["error_context"]["episode_id"] == identity
    await subject.service.reconcile()
    assert await subject.service.notice_rows() == []
    await subject.queue.drain_once()
    assert subject.provider.pastes == []
