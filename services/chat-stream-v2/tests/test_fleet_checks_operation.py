"""Fleet check operation: scheduling, catch-up, receipts, faults and the guidance handler."""
from datetime import datetime
import json
import os
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from fleet_world import Clock, episodes, lane, make, notices, observe, put, rows, seat
from test_desk_heartbeat import OPERATOR
from test_assistant_owed import ROOT
from test_thread_publish_tags import run

SPEC = "spec_demo__alpha"
CHICAGO = ZoneInfo("America/Chicago")


async def gap_world(h, mode="on"):
    clock = Clock()
    feature = make(h, clock)
    await feature.initialize()
    await put(h, "check.fleet.mode", mode)
    dead = await seat(h, "lead-dead", status="closed")
    await lane(h, "wl-a", [SPEC], bound=dead)
    await observe(h, {SPEC: "in_progress"})
    return feature, clock, dead


async def passes(feature, clock, count, step=300):
    ran = 0
    for _ in range(count):
        ran += len(await feature.fleet.tick())
        clock.advance(step)
    return ran


async def state(h, key="fleet"):
    found = await h.store.read_feature(lambda c: c.execute("SELECT * FROM v2_fleet_check_state WHERE key=?", (key,)).fetchone())
    return dict(found) if found else None


def test_off_checks_do_nothing_on_the_wake(tmp_path):
    async def body(h):
        clock = Clock()
        feature = make(h, clock)
        await feature.initialize()
        await lane(h, "wl-a", [SPEC], bound=await seat(h, "lead-dead", status="closed"))
        await observe(h, {SPEC: "in_progress"})
        for _ in range(5):
            assert await feature.fleet.tick() == []
            clock.advance(300)
        assert await rows(h, "SELECT count(*) FROM v2_fleet_check_state") == [(0,)]
        assert await rows(h, "SELECT count(*) FROM v2_fleet_check_evidence") == [(0,)]
        assert await notices(h) == []
    run(tmp_path, body)


def test_observe_records_what_it_would_send_and_never_sends_or_consumes(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h, "observe")
        await passes(feature, clock, 4)
        assert await notices(h) == []
        evidence = [json.loads(r[0]) for r in await rows(h, "SELECT payload_json FROM v2_fleet_check_evidence ORDER BY id")]
        assert [e["would_send"] for e in evidence if e.get("would_send")] == [
            [{"lane_id": "wl-a", "occurrence": 1, "specs": [SPEC]}]]
        assert all("sent" not in e for e in evidence)
        (episode,) = await episodes(h)
        assert episode["state"] == "pending" and json.loads(episode["handled_json"]) == {}
        # Turning it on afterwards still acts once on the unconsumed gap.
        await put(h, "check.fleet.mode", "on")
        await passes(feature, clock, 2)
        assert len(await notices(h)) == 1
    run(tmp_path, body)


def test_a_backlog_of_missed_ticks_becomes_one_pass(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h)
        assert await passes(feature, clock, 1) == 1
        before = (await state(h))["last_eval_at"]
        clock.advance(86_400)
        assert await feature.fleet.tick() == ["fleet"]
        assert await feature.fleet.tick() == []
        after = await state(h)
        assert after["last_eval_at"] > before and after["next_due_at"] == pytest.approx(clock() + 300)
    run(tmp_path, body)


def test_a_quiet_day_makes_no_notice_no_spawn_and_no_model_input(tmp_path):
    async def body(h):
        feature, clock = None, Clock()
        feature = make(h, clock)
        await feature.initialize()
        await put(h, "check.fleet.mode", "on")
        await put(h, "check.guidance.mode", "on")
        healthy = await seat(h, "lead-live")
        await lane(h, "wl-a", [SPEC], bound=healthy)
        await observe(h, {SPEC: "in_progress"})
        before = await rows(h, "SELECT (SELECT count(*) FROM v2_outbound_notices),(SELECT count(*) FROM sessions),"
                                "(SELECT count(*) FROM v2_tell_deliveries)")
        ran = {"fleet": 0, "guidance": 0}
        handler = feature.fleet.handlers["fleet"]
        original = handler.apply

        def counting(*args):
            ran["fleet"] += 1
            return original(*args)
        handler.apply = counting
        try:
            for _ in range(2880):
                for key in await feature.fleet.tick():
                    ran[key] += 1 if key != "fleet" else 0
                clock.advance(30)
        finally:
            handler.apply = original
        assert ran["fleet"] == 288
        assert await rows(h, "SELECT (SELECT count(*) FROM v2_outbound_notices),(SELECT count(*) FROM sessions),"
                              "(SELECT count(*) FROM v2_tell_deliveries)") == before
        # A steady day writes one evidence row, not one per pass.
        assert await rows(h, "SELECT count(*) FROM v2_fleet_check_evidence WHERE key='fleet'") == [(1,)]
    run(tmp_path, body)


def test_a_stale_destination_goes_to_the_current_desk(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h)
        await passes(feature, clock, 3)
        (first,) = await notices(h)
        assert first["recipient_stream_id"] == ROOT
        await lane(h, "wl-b", [SPEC + "2"], bound=await seat(h, "lead-dead-2", status="closed"))
        await observe(h, {SPEC + "2": "in_progress"})
        await feature.fleet.tick()
        clock.advance(700)
        handler = feature.fleet.handlers["fleet"]
        ctx = feature.fleet.context("p")
        # The pass reads against the old desk; the real desk binding then moves before the commit.
        collected = await h.store.read_feature(lambda c: handler.collect(c, clock(), ctx))
        assert collected["desk"] == [ROOT, h.generation]
        successor = await seat(h, "successor", role="lead")
        await h.store.submit(lambda c: c.execute("UPDATE sessions SET pane_status='pane_alive' WHERE host='fixture-root' "
                                                 "AND session_name='visible'").connection.commit())
        binding = await h.store.get_assistant_binding(env_binding=h.composite._env_binding(), name=h.composite.env_config.name)
        from test_assistant_hot_rebind import record_handoff_proof
        await record_handoff_proof(h.store, successor["stream"], ROOT)
        receipt = await h.composite.rebind(
            {"type": "assistant.rebind", "request_id": "rebind-1", "expected_revision": binding["revision"],
             "target_stream_id": successor["stream"], "target_generation": successor["generation"],
             "clear": False}, actor_stream_id=successor["stream"])
        assert receipt["new_binding"]["stream_id"] == successor["stream"]
        await h.store.submit(lambda c: feature.fleet.commit(c, "fleet", handler, collected, ctx))
        new = [n for n in await notices(h) if n["notice_id"] != first["notice_id"]]
        assert [n["recipient_stream_id"] for n in new] in ([], [successor["stream"]])
        assert all(n["meta"]["recipient_generation"] == successor["generation"] for n in new)
        assert all(n["recipient_stream_id"] != ROOT for n in new)
    run(tmp_path, body)


def test_an_uncertain_receipt_is_kept_and_never_resent(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h)
        await passes(feature, clock, 4)
        (notice,) = await notices(h)

        def attempted(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET attempts=2,lease_until=unixepoch('now')+3600 WHERE notice_id=?",
                             (notice["notice_id"],))
        await h.store.submit(attempted)
        await passes(feature, clock, 4)
        assert len(await notices(h)) == 1

        def lost(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET terminal_at='2026-12-13T00:00:00Z',"
                             "terminal_reason='delivery_unconfirmed',lease_until=NULL WHERE notice_id=?", (notice["notice_id"],))
        await h.store.submit(lost)
        await passes(feature, clock, 4)
        assert len(await notices(h)) == 1
        assert (await episodes(h))[0]["state"] == "unconfirmed"
        assert "unconfirmed" in (await state(h))["outstanding_reason"]
    run(tmp_path, body)


def test_unavailable_reads_back_off_and_raise_one_fault_in_on_mode(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h)
        handler = feature.fleet.handlers["fleet"]
        original = handler.collect

        def broken(*args):
            raise TimeoutError("source unavailable")
        handler.collect = broken
        try:
            assert await feature.fleet.tick() == []
            first = await state(h)
            assert first["fail_count"] == 1 and first["backoff_until"] == pytest.approx(clock() + 30)
            clock.advance(10)
            assert await feature.fleet.tick() == []          # still backing off, no read attempted
            assert (await state(h))["fail_count"] == 1
            clock.advance(25)
            await feature.fleet.tick()
            clock.advance(61)
            await feature.fleet.tick()
            second = await state(h)
            assert second["fail_count"] == 3 and second["fault_notice_id"]
            assert len(await notices(h, "fleet_check_fault")) == 1
            for _ in range(5):
                clock.advance(601)
                await feature.fleet.tick()
            assert len(await notices(h, "fleet_check_fault")) == 1
            shown = next(r for r in (await feature.fleet.read(OPERATOR))["checks"] if r["key"] == "fleet")
            assert shown["failures"] >= 3 and shown["outstanding_reason"].startswith("read_failed")
        finally:
            handler.collect = original
        clock.advance(601)
        assert await feature.fleet.tick() == ["fleet"]
        recovered = await state(h)
        assert recovered["fail_count"] == 0 and recovered["last_error"] is None
        assert len(await notices(h, "fleet_check_fault")) == 1
    run(tmp_path, body)


def test_observe_mode_failures_raise_no_fault(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h, "observe")
        handler = feature.fleet.handlers["fleet"]
        original = handler.collect
        handler.collect = lambda *a: (_ for _ in ()).throw(TimeoutError("x"))
        try:
            for _ in range(6):
                await feature.fleet.tick()
                clock.advance(601)
        finally:
            handler.collect = original
        assert (await state(h))["fail_count"] >= 3
        assert await notices(h, "fleet_check_fault") == []
    run(tmp_path, body)


def test_a_disable_queued_behind_a_pass_wins_at_dispatch(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h)
        await passes(feature, clock, 2)
        clock.advance(700)
        handler = feature.fleet.handlers["fleet"]
        ctx = feature.fleet.context("p")
        collected = await h.store.read_feature(lambda c: handler.collect(c, clock(), ctx))
        await put(h, "check.fleet.mode", "off")
        assert await h.store.submit(lambda c: feature.fleet.commit(c, "fleet", handler, collected, ctx)) is False
        assert await notices(h) == []
    run(tmp_path, body)


@pytest.mark.parametrize("stop", ["off", "observe", "remove"])
def test_off_observe_and_remove_withdraw_an_unsent_notice_and_on_acts_again(tmp_path, stop):
    async def body(h):
        feature, clock, _ = await gap_world(h)
        await passes(feature, clock, 4)
        (notice,) = await notices(h)
        if stop == "remove":
            await feature.fleet.remove(OPERATOR, "fleet")
        else:
            await put(h, "check.fleet.mode", stop)
        (after,) = await notices(h)
        assert after["terminal_reason"] == "fleet_check_off" and not after["delivered_at"]
        await put(h, "check.fleet.mode", "on")
        await passes(feature, clock, 3)
        live = [n for n in await notices(h) if not n["terminal_at"]]
        assert len(live) == 1 and live[0]["notice_id"] != notice["notice_id"]
        assert len(await notices(h)) == 2
    run(tmp_path, body)


def test_a_delivered_notice_is_never_withdrawn_or_repeated(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h)
        await passes(feature, clock, 4)

        def delivered(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET delivered_at='2026-12-13T00:00:00Z'")
        await h.store.submit(delivered)
        await put(h, "check.fleet.mode", "off")
        await put(h, "check.fleet.mode", "on")
        await passes(feature, clock, 4)
        (notice,) = await notices(h)
        assert notice["delivered_at"] and notice["terminal_reason"] is None
    run(tmp_path, body)


def test_restart_keeps_the_schedule_and_the_cursor(tmp_path):
    async def body(h):
        feature, clock, _ = await gap_world(h)
        await passes(feature, clock, 1)
        saved = await state(h)
        replacement = make(h, clock)
        await replacement.initialize()
        clock.at = saved["next_due_at"] - 1
        assert await replacement.fleet.tick() == []
        assert (await state(h))["next_due_at"] == saved["next_due_at"]
        clock.advance(2)
        assert await replacement.fleet.tick() == ["fleet"]
    run(tmp_path, body)


def test_independent_checks_one_failing_does_not_stop_the_other(tmp_path):
    async def body(h):
        clock = Clock()
        feature = make(h, clock)
        await feature.initialize()
        await put(h, "check.fleet.mode", "on")
        await put(h, "check.guidance.mode", "observe")
        await put(h, "check.guidance.interval_s", "60")
        handler = feature.fleet.handlers["fleet"]
        original = handler.collect
        handler.collect = lambda *a: (_ for _ in ()).throw(TimeoutError("x"))
        try:
            assert await feature.fleet.tick() == ["guidance"]
        finally:
            handler.collect = original
        assert (await state(h, "guidance"))["fail_count"] == 0
        assert (await state(h))["fail_count"] == 1
    run(tmp_path, body)


@pytest.mark.parametrize("after,expected", [
    (datetime(2026, 3, 7, 12, 0, tzinfo=CHICAGO), datetime(2026, 3, 8, 8, 55, tzinfo=CHICAGO)),
    (datetime(2026, 3, 8, 9, 0, tzinfo=CHICAGO), datetime(2026, 3, 9, 8, 55, tzinfo=CHICAGO)),
    (datetime(2026, 10, 31, 12, 0, tzinfo=CHICAGO), datetime(2026, 11, 1, 8, 55, tzinfo=CHICAGO)),
    (datetime(2026, 11, 1, 8, 55, tzinfo=CHICAGO), datetime(2026, 11, 2, 8, 55, tzinfo=CHICAGO)),
    (datetime(2026, 12, 13, 8, 54, 59, tzinfo=CHICAGO), datetime(2026, 12, 13, 8, 55, tzinfo=CHICAGO)),
])
def test_the_guidance_anchor_is_local_time_across_daylight_saving(after, expected):
    from fleet_checks import next_due

    assert next_due("guidance", 86400, after.timestamp()) == expected.timestamp()
    # A custom interval is a plain interval, and the fleet check has no anchor.
    assert next_due("guidance", 7200, after.timestamp()) == after.timestamp() + 7200
    assert next_due("fleet", 300, after.timestamp()) == after.timestamp() + 300


def test_guidance_waits_for_its_anchor_then_runs_once_a_day(tmp_path):
    async def body(h):
        from fleet_checks import next_due

        clock = Clock(datetime(2026, 12, 13, 9, 0, tzinfo=CHICAGO).timestamp())
        feature = make(h, clock)
        await feature.initialize()
        await put(h, "check.guidance.mode", "observe")
        assert await feature.fleet.tick() == []
        due = (await state(h, "guidance"))["next_due_at"]
        assert due == datetime(2026, 12, 14, 8, 55, tzinfo=CHICAGO).timestamp()
        clock.at = due - 1
        assert await feature.fleet.tick() == []
        clock.at = due + 5
        assert await feature.fleet.tick() == ["guidance"]
        assert (await state(h, "guidance"))["next_due_at"] == next_due("guidance", 86400, clock())
        assert await feature.fleet.tick() == []
        shown = next(r for r in (await feature.fleet.read(OPERATOR))["checks"] if r["key"] == "guidance")
        assert shown["last_eval_at"] == due + 5 and shown["last_evidence"]["payload"] == {"handler": "stub"}
    run(tmp_path, body)


class FakeCursor:
    def __init__(self, result):
        self.calls, self.result = [], result

    def run_check(self, conn, now, mode, *, cfg, desk, packet_dir):
        self.calls.append({"mode": mode, "cfg": cfg, "desk": desk, "packet_dir": packet_dir})
        return self.result


SCOPES = ["scope-one", "scope-two/", "scope-three/sub/", "scope-four/", "scope-five/", "scope-six"]


def write_config(tmp_path, **fields):
    path = tmp_path / "guidance.json"
    path.write_text(json.dumps({"repo": "/srv/memory", "packet_dir": "/srv/packets", "scopes": SCOPES} | fields))
    return str(path)


def test_the_guidance_handler_passes_the_configured_scopes_through_unchanged(tmp_path):
    async def body(h):
        from fleet_checks import register_handler, HANDLERS
        from fleet_guidance import GuidanceHandler

        cursor = FakeCursor({"status": "observed", "batches": 2, "cursor": "abc123", "outstanding": "2 batches"})
        previous = HANDLERS["guidance"]
        register_handler("guidance", GuidanceHandler(config_path=write_config(tmp_path), module=cursor))
        try:
            clock = Clock()
            feature = make(h, clock)
            await feature.initialize()
            await put(h, "check.guidance.mode", "observe")
            await put(h, "check.guidance.interval_s", "60")
            assert await feature.fleet.tick() == ["guidance"]
        finally:
            register_handler("guidance", previous)
        (call,) = cursor.calls
        assert call["cfg"]["scopes"] == SCOPES and len(call["cfg"]["scopes"]) == 6
        assert call["cfg"]["repo"] == "/srv/memory" and call["packet_dir"] == "/srv/packets"
        assert call["mode"] == "observe" and call["desk"]["stream_id"] == ROOT
        saved = await state(h, "guidance")
        assert (saved["cursor"], saved["outstanding_reason"]) == ("abc123", "2 batches")
        (evidence,) = await rows(h, "SELECT payload_json FROM v2_fleet_check_evidence WHERE key='guidance'")
        assert json.loads(evidence[0]) == {"status": "observed", "batches": 2, "cursor": "abc123",
                                           "outstanding": "2 batches"}
    run(tmp_path, body)


@pytest.mark.parametrize("fields", [
    {"scopes": None}, {"scopes": []}, {"scopes": ["a", "a"]}, {"scopes": ["a", ""]}, {"scopes": "a"},
    {"repo": ""}, {"packet_dir": None},
])
def test_the_guidance_scopes_are_never_defaulted(tmp_path, fields):
    from fleet_guidance import load_config

    path = tmp_path / "guidance.json"
    base = {"repo": "/r", "packet_dir": "/p", "scopes": ["a"]}
    merged = base | fields
    path.write_text(json.dumps({k: v for k, v in merged.items() if v is not None}))
    with pytest.raises(ValueError, match="guidance_config_invalid"):
        load_config(str(path))
    with pytest.raises(ValueError, match="guidance_config_missing"):
        load_config(None)
    with pytest.raises(ValueError, match="guidance_config_unreadable"):
        load_config(str(tmp_path / "absent.json"))


def test_a_missing_guidance_config_is_a_counted_failure_not_a_silent_pass(tmp_path, monkeypatch):
    async def body(h):
        from fleet_checks import register_handler, HANDLERS
        from fleet_guidance import GuidanceHandler

        monkeypatch.delenv("PENTACLE_GUIDANCE_CHECK_CONFIG", raising=False)
        previous = HANDLERS["guidance"]
        register_handler("guidance", GuidanceHandler(module=FakeCursor({})))
        try:
            clock = Clock()
            feature = make(h, clock)
            await put(h, "check.guidance.mode", "observe")
            await put(h, "check.guidance.interval_s", "60")
            await feature.fleet.tick()
        finally:
            register_handler("guidance", previous)
        saved = await state(h, "guidance")
        assert saved["fail_count"] == 1 and saved["outstanding_reason"] == "read_failed:ValueError"
    run(tmp_path, body)


def test_the_guidance_key_stays_on_the_stub_even_when_a_guidance_cursor_is_importable():
    """Wiring the real cursor is a separate integration change built against its merged API."""
    import subprocess
    import sys
    from pathlib import Path

    code = ("import sys, types\n"
            "fake = types.ModuleType('guidance_cursor')\n"
            "fake.run_check = lambda *args, **kwargs: {}\n"
            "sys.modules['guidance_cursor'] = fake\n"
            "import fleet_checks\n"
            "print(type(fleet_checks.HANDLERS['guidance']).__name__)\n")
    here = Path(__file__).parents[1]
    result = subprocess.run([sys.executable, "-c", code], cwd=here, capture_output=True, text=True, timeout=60,
                            env={**os.environ, "PYTHONPATH": os.pathsep.join([str(here), str(here.parent)])})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "StubHandler"
