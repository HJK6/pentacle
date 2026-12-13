"""The guidance check on the heartbeat scheduler: off, observe and on against a synthetic repository."""
from datetime import datetime
import json
import os
from zoneinfo import ZoneInfo

import pytest

import fleet_checks
import guidance_cursor as gc
import guidance_selector as sel
from fleet_world import Clock, make, notices, put, rows
from guidance_world import SCOPES, guidance_tables, guidance_world
from test_assistant_owed import ROOT
from test_desk_heartbeat import OPERATOR
from test_fleet_checks_operation import state, write_anchor
from test_handoff_custody import Recorded
from test_thread_publish_tags import run
from outbound_notices import OutboundNoticeQueue

CHICAGO = ZoneInfo("America/Chicago")


async def start(h, mode):
    clock = Clock()
    feature = make(h, clock)
    await feature.initialize()
    feature.retro = await guidance_tables(h)
    await put(h, "check.guidance.mode", mode)
    return feature, clock


def attach(feature, queue):
    """Both guards as the daemon assembly registers them."""
    feature.fleet.attach(queue)
    feature.retro.attach(queue, enabled=feature.fleet.guidance_enabled)


async def evidence(h):
    found = await rows(h, "SELECT payload_json FROM v2_fleet_check_evidence WHERE key='guidance' ORDER BY id")
    return [json.loads(row[0]) for row in found]


async def guidance_notices(h):
    return await notices(h, "guidance_batch")


async def batches(h):
    return await rows(h, "SELECT state,attempt FROM v2_guidance_batch ORDER BY seq")


def auth(h):
    return {"token_verified": True, "stream_id": ROOT, "session_generation": h.generation}


def test_the_six_configured_scopes_reach_the_selector_unchanged_and_are_never_defaulted(tmp_path, monkeypatch):
    async def body(h):
        guidance_world(tmp_path, monkeypatch)
        seen = []
        real = gc.prepare

        def spy(conn, now, mode, *, cfg, **kw):
            seen.append(cfg)
            return real(conn, now, mode, cfg=cfg, **kw)
        monkeypatch.setattr(gc, "prepare", spy)
        feature, _ = await start(h, "observe")
        assert await feature.fleet.tick() == ["guidance"]
        (cfg,) = seen
        assert isinstance(cfg, sel.Config) and cfg.scopes == tuple(SCOPES) and len(cfg.scopes) == 6
        assert cfg.scopes != sel.SCOPES
    run(tmp_path, body)


def test_off_does_nothing(tmp_path, monkeypatch):
    async def body(h):
        repo = guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "off")
        for _ in range(4):
            assert await feature.fleet.tick() == []
            clock.advance(86400)
        assert await rows(h, "SELECT count(*) FROM v2_fleet_check_state") == [(0,)]
        assert await rows(h, "SELECT count(*) FROM v2_guidance_cursor") == [(0,)]
        assert not repo.packets.exists()
    run(tmp_path, body)


def test_observe_persists_what_it_would_do_and_changes_nothing(tmp_path, monkeypatch):
    async def body(h):
        repo = guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "observe")
        assert await feature.fleet.tick() == ["guidance"]
        (payload,) = await evidence(h)
        assert payload["status"] == "observe"
        would = payload["would"]
        assert would["batch"]["parts"] == 1 and would["advance_read_to"] == repo.change
        assert await rows(h, "SELECT count(*) FROM v2_guidance_cursor") == [(0,)]
        assert await rows(h, "SELECT count(*) FROM v2_guidance_batch") == [(0,)]
        assert await guidance_notices(h) == [] and not repo.packets.exists()
        saved = await state(h, "guidance")
        assert saved["last_mode"] == "observe" and saved["outstanding_reason"] is None
        clock.advance(86401)
        assert await feature.fleet.tick() == ["guidance"]
        assert len(await evidence(h)) == 1
    run(tmp_path, body)


def test_on_queues_one_batch_for_the_current_desk_and_stages_its_packet(tmp_path, monkeypatch):
    async def body(h):
        repo = guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "on")
        assert await feature.fleet.tick() == ["guidance"]
        (notice,) = await guidance_notices(h)
        assert notice["recipient_stream_id"] == ROOT and notice["meta"]["recipient_generation"] == h.generation
        batch_id = notice["meta"]["batch_id"]
        assert (repo.packets / f"{batch_id}.json").is_file() and notice["meta"]["packet_file"]
        assert await batches(h) == [("prepared", 1)]
        saved = await state(h, "guidance")
        assert saved["cursor"] == repo.change and saved["outstanding_reason"] == "1 batches unreviewed"
        (payload,) = await evidence(h)
        assert payload["status"] == "prepared" and payload["batch_id"] == batch_id
        clock.advance(86401)
        assert await feature.fleet.tick() == ["guidance"]
        assert len(await guidance_notices(h)) == 1
    run(tmp_path, body)


def test_no_git_process_runs_in_the_writer_and_the_cursor_opens_no_transaction(tmp_path, monkeypatch):
    async def body(h):
        guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "on")
        calls, writer, opened = [], [False], []
        real_git, commit, real_apply = sel.subprocess.run, feature.fleet.commit, gc.apply

        def git_spy(*args, **kwargs):
            calls.append(writer[0])
            return real_git(*args, **kwargs)

        def commit_spy(*args):
            writer[0] = True
            try:
                return commit(*args)
            finally:
                writer[0] = False

        def apply_spy(conn, *args, **kwargs):
            opened.append(conn.in_transaction)
            return real_apply(conn, *args, **kwargs)
        monkeypatch.setattr(sel.subprocess, "run", git_spy)
        monkeypatch.setattr(feature.fleet, "commit", commit_spy)
        monkeypatch.setattr(gc, "apply", apply_spy)
        assert await feature.fleet.tick() == ["guidance"]
        assert calls and not any(calls)
        assert opened == [True]
    run(tmp_path, body)


def test_turning_the_check_off_observe_or_removing_it_withdraws_the_queued_notice(tmp_path, monkeypatch):
    async def body(h):
        guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "on")
        for stop in ("off", "observe", "remove"):
            await feature.fleet.tick()
            (notice,) = [n for n in await guidance_notices(h) if not n["terminal_at"]]
            if stop == "remove":
                await feature.fleet.remove(OPERATOR, "guidance")
            else:
                await put(h, "check.guidance.mode", stop)
            after = [n for n in await guidance_notices(h) if n["notice_id"] == notice["notice_id"]][0]
            assert after["terminal_reason"] == "fleet_check_off" and not after["delivered_at"]
            assert (await batches(h))[-1][0] == "failed"
            await put(h, "check.guidance.mode", "on")
            clock.advance(1)
        # The failed batch goes out again under its next attempt, never lost and never doubled.
        await feature.fleet.tick()
        live = [n for n in await guidance_notices(h) if not n["terminal_at"]]
        assert [n["meta"]["attempt"] for n in live] == [4] and len(await batches(h)) == 1
    run(tmp_path, body)


def test_a_notice_leased_while_the_check_is_turned_off_is_refused_at_delivery(tmp_path, monkeypatch):
    async def body(h):
        guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "on")
        transport = Recorded()
        queue = OutboundNoticeQueue(h.store, transport)
        attach(feature, queue)
        await feature.fleet.tick()
        (notice,) = await guidance_notices(h)

        def lease(conn, until):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET lease_until=?,lease_owner='t' WHERE notice_id=?",
                             (until, notice["notice_id"]))
        await h.store.submit(lambda c: lease(c, 4_000_000_000))
        await put(h, "check.guidance.mode", "off")
        await h.store.submit(lambda c: lease(c, None))
        await queue.drain_once(kinds={"guidance_batch"}, force=True)
        assert transport.pasted == []
        (after,) = await guidance_notices(h)
        assert after["terminal_reason"] == "fleet_check_off" and (await batches(h)) == [("failed", 1)]
    run(tmp_path, body)


def test_a_reviewed_batch_is_not_delivered_from_a_stale_notice(tmp_path, monkeypatch):
    async def body(h):
        guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "on")
        transport = Recorded()
        queue = OutboundNoticeQueue(h.store, transport)
        attach(feature, queue)
        await feature.fleet.tick()
        (notice,) = await guidance_notices(h)
        batch_id = notice["meta"]["batch_id"]
        await feature.retro.request(h.composite, "guidance", "review", {"batch_id": batch_id, "status": "reviewed",
                                                              "covered_parts": [1], "findings": 0,
                                                              "type": "assistant.guidance.review"}, auth(h))
        await queue.drain_once(kinds={"guidance_batch"}, force=True)
        assert transport.pasted == []
        (after,) = await guidance_notices(h)
        assert after["terminal_reason"] == "guidance_batch_stale"
    run(tmp_path, body)


def test_an_on_mode_batch_is_delivered_read_and_reviewed_through_the_desk_verbs(tmp_path, monkeypatch):
    async def body(h):
        repo = guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "on")
        transport = Recorded()
        queue = OutboundNoticeQueue(h.store, transport)
        attach(feature, queue)
        await feature.fleet.tick()
        await queue.drain_once(kinds={"guidance_batch"}, force=True)
        (notice,) = await guidance_notices(h)
        assert transport.pasted == [(notice["tell_id"], ROOT)] and notice["delivered_at"]
        batch_id = notice["meta"]["batch_id"]
        read = await feature.retro.request(h.composite, "guidance", "read", {"batch_id": batch_id, "packet": True,
                                                                  "type": "assistant.guidance.read"}, auth(h))
        assert read["parts"] == 1 and "Rule A" in read["commission"] and read["packet"]["batch_id"] == batch_id
        done = await feature.retro.request(h.composite, "guidance", "review", {"batch_id": batch_id, "status": "reviewed",
                                                                    "covered_parts": [1], "findings": 1,
                                                                    "type": "assistant.guidance.review"}, auth(h))
        assert done == {"status": "reviewed", "batch_id": batch_id, "covered_parts": [1]}
        snap = await h.store.submit(lambda c: gc.snapshot(c))
        assert snap["coverage_complete"] and snap["cursor"]["reviewed_sha"] == snap["cursor"]["read_sha"] == repo.change
        clock.advance(86401)
        await feature.fleet.tick()
        assert len(await guidance_notices(h)) == 1 and (await state(h, "guidance"))["outstanding_reason"] is None
    run(tmp_path, body)


def test_without_a_desk_the_pass_holds_and_retries_soon_without_losing_the_batch(tmp_path, monkeypatch):
    async def body(h):
        guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "on")

        def desk(conn, closed):
            with conn:
                conn.execute("UPDATE sessions SET status=? WHERE host=? AND session_name=?",
                             ("closed" if closed else "open", "fixture-root", "visible"))
        await h.store.submit(lambda c: desk(c, True))
        assert await feature.fleet.tick() == ["guidance"]
        (payload,) = await evidence(h)
        assert payload["status"] == "held_no_desk" and await guidance_notices(h) == []
        assert (await state(h, "guidance"))["next_due_at"] == pytest.approx(clock() + 300)
        await h.store.submit(lambda c: desk(c, False))
        clock.advance(301)
        assert await feature.fleet.tick() == ["guidance"]
        assert len(await guidance_notices(h)) == 1
    run(tmp_path, body)


def test_a_mode_that_changed_during_the_read_is_not_applied_and_runs_again_soon(tmp_path, monkeypatch):
    async def body(h):
        guidance_world(tmp_path, monkeypatch)
        feature, clock = await start(h, "observe")
        # The setting changes between the read and the commit.
        real_write, flipped = feature.fleet.write, []

        async def write_after_flip(operation):
            if not flipped:
                flipped.append(await put(h, "check.guidance.mode", "on"))
            return await real_write(operation)
        monkeypatch.setattr(feature.fleet, "write", write_after_flip)
        assert await feature.fleet.tick() == ["guidance"]
        (payload,) = await evidence(h)
        assert payload["status"] == "mode_changed" and await guidance_notices(h) == []
        assert (await state(h, "guidance"))["next_due_at"] == pytest.approx(clock() + 300)
    run(tmp_path, body)


@pytest.mark.parametrize("breakage,code", [
    ("missing_config", "guidance_config_missing"),
    ("bad_repo", "guidance_ref_missing"),
    ("bad_ref", "guidance_ref_missing"),
])
def test_a_source_that_cannot_be_read_is_a_counted_failure_with_its_reason(tmp_path, monkeypatch, breakage, code):
    async def body(h):
        repo = guidance_world(tmp_path, monkeypatch)
        if breakage == "missing_config":
            monkeypatch.delenv("PENTACLE_GUIDANCE_CHECK_CONFIG")
        elif breakage == "bad_repo":
            repo.config.write_text(json.dumps(json.loads(repo.config.read_text()) | {"repo": str(tmp_path / "nowhere")}))
        else:
            repo.config.write_text(json.dumps(json.loads(repo.config.read_text()) | {"ref": "no-such-ref"}))
        feature, clock = await start(h, "on")
        assert await feature.fleet.tick() == []
        saved = await state(h, "guidance")
        assert saved["fail_count"] == 1 and saved["outstanding_reason"] == f"read_failed:{code}"
        assert await guidance_notices(h) == [] and await rows(h, "SELECT count(*) FROM v2_guidance_cursor") == [(0,)]
    run(tmp_path, body)


@pytest.mark.parametrize("start_at,expect", [
    # Fall back (clocks go back on 2026-11-01) and spring forward (2027-03-14), through the real scheduler.
    (datetime(2026, 10, 31, 12, 0, tzinfo=CHICAGO), datetime(2026, 11, 1, 9, 0, tzinfo=CHICAGO)),
    (datetime(2027, 3, 13, 12, 0, tzinfo=CHICAGO), datetime(2027, 3, 14, 9, 0, tzinfo=CHICAGO)),
])
def test_the_private_nine_oclock_anchor_holds_across_both_daylight_transitions(tmp_path, monkeypatch, start_at, expect):
    async def body(h):
        guidance_world(tmp_path, monkeypatch, quiet=True)
        await guidance_tables(h)
        write_anchor(tmp_path, monkeypatch)
        clock = Clock(start_at.timestamp())
        feature = make(h, clock)
        await feature.initialize()
        await put(h, "check.guidance.mode", "observe")
        assert await feature.fleet.tick() == []
        due = (await state(h, "guidance"))["next_due_at"]
        assert due == expect.timestamp()
        # The day is 23 or 25 hours long, never a fixed 24.
        assert abs((due - start_at.timestamp()) / 3600 - 21) < 1.01
        clock.at = due - 1
        assert await feature.fleet.tick() == []
        clock.at = due + 1
        assert await feature.fleet.tick() == ["guidance"]
        after = (await state(h, "guidance"))["next_due_at"]
        assert datetime.fromtimestamp(after, CHICAGO).hour == 9 and datetime.fromtimestamp(after, CHICAGO).minute == 0
        assert datetime.fromtimestamp(after, CHICAGO).date() > expect.date()
    run(tmp_path, body)
