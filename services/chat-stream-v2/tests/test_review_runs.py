"""Recurring review journeys through the authenticated daemon dispatcher."""
import asyncio
from datetime import datetime, timedelta, timezone
import uuid

import pytest

from test_recurring_fd_authority import fd_harness, B, OTHER, REASON, foreign
from window_schedule import _iso


async def enrolled(h, **settings):
    rid = await foreign(h, parent="assistant", account="first")
    update = await h.rpc("update", recurring_id=rid, account="second", reason=REASON)
    assert update["type"] == "schedule.recurring.update.ok"
    async def parent():
        return B
    h.surface.assistant_binding = parent
    await h.surface.initialize_reviews()
    answer = await h.rpc("review", recurring_id=rid, action="enroll", data={
        "position": "first", "checks": ["changes"], "evidence": "initial review", **settings})
    assert answer["type"] == "schedule.recurring.review.ok", answer
    return rid


@pytest.mark.parametrize("mutation", ["pause", "delete"])
def test_due_before_mutation_and_restart(tmp_path, mutation):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            # Use the previous real daily occurrence, even just after the fixture's UTC cutoff.
            next_due = datetime.fromisoformat((await h.row(rid))["next_fire_at_utc"])
            due = _iso(next_due - timedelta(days=1))
            await h.write_fixture("UPDATE v2_recurring_schedules SET next_fire_at_utc=?", (due,))
            from test_recurring_schedule import operator_message
            await getattr(h.surface, "recurring_" + mutation)(
                operator_message("schedule.recurring." + mutation, recurring_id=rid))
            await h.surface.initialize_reviews()
            await h.surface.reconcile_reviews()
            reply = await h.rpc("review", recurring_id=rid, action="history")
            assert [(r["due"], r["state"]) for r in reply["runs"]] == [(due, "failed")]
            assert len(reply["issues"]) == 1
    asyncio.run(go())


async def history(h, rid):
    return await h.rpc("review", recurring_id=rid, action="history")


async def set_next_due(h, rid, moment):
    await h.write_fixture("UPDATE v2_recurring_schedules SET next_fire_at_utc=? WHERE recurring_id=?",
                          (_iso(moment), rid))


async def fire(h, rid, moment):
    await set_next_due(h, rid, moment)
    assert await h.surface.materialise_due_recurring(now=moment) == 1
    return (await history(h, rid))["runs"][0]


def test_manual_refusal_replays_without_launch_and_conflicts_on_changed_input(tmp_path):
    from test_recurring_schedule import operator_message
    from sessions import VerbError
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            moment = datetime.now(timezone.utc)
            first = await fire(h, rid, moment)
            msg = operator_message("schedule.recurring.run", recurring_id=rid)
            with pytest.raises(VerbError, match="previous_run_open"):
                await h.surface.recurring_run(msg)
            await h.write_fixture("UPDATE v2_schedules SET state='failed' WHERE schedule_id=?",
                                  (first["schedule"],))
            await h.surface.initialize_reviews()
            await h.surface.reconcile_reviews()
            with pytest.raises(VerbError, match="previous_run_open"):
                await h.surface.recurring_run(msg)
            with pytest.raises(VerbError, match="different input"):
                await h.surface.recurring_run({**msg, "changed": True})
            assert len((await history(h, rid))["runs"]) == 2
            new = await h.surface.recurring_run({**msg, "request_id": str(uuid.uuid4())})
            assert new["schedule_id"] != first["schedule"]
    asyncio.run(go())


@pytest.mark.parametrize("pause", [True, False])
def test_capacity_retry_then_notice_and_desk_handoff(tmp_path, monkeypatch, pause):
    from test_recurring_retirement import C
    # Away from the rule's 11:30 daily time, so no extra occurrence falls inside the polls.
    moment = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz)
    monkeypatch.setattr("window_schedule.datetime", Clock)
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            run = await fire(h, rid, moment)
            # Keep the daily occurrence outside the retry and desk handoff window.
            next_due = moment + timedelta(minutes=90)
            await set_next_due(h, rid, next_due)
            async def refuse(sid):
                from sessions import VerbError
                h.spawn.response = {"type":"spawn.error", "error_code":"commissioner_live_seat_limit"}
                with pytest.raises(VerbError, match="dispatch failed"):
                    await h.surface._fire_schedule(sid)
            await refuse(run["schedule"])
            await h.surface.reconcile_reviews(moment)
            assert not (await history(h, rid))["issues"]
            if pause:
                from test_recurring_schedule import operator_message
                await h.surface.recurring_pause(operator_message("schedule.recurring.pause", recurring_id=rid))
                await h.surface.reconcile_reviews(moment + timedelta(seconds=65))
                assert len(h.spawn.calls) == 1
                assert (await history(h, rid))["runs"][0]["reason"] == "retry_cancelled"
                return
            await h.surface.reconcile_reviews(moment + timedelta(seconds=65))
            retry, = (await history(h, rid))["runs"]
            assert retry["run"] == run["run"] and retry["schedule"] != run["schedule"]
            await refuse(retry["schedule"])
            await h.surface.reconcile_reviews(moment + timedelta(seconds=70))
            await h.surface.reconcile_reviews(moment + timedelta(seconds=75))
            info = await history(h, rid)
            assert info["runs"][0]["state"] == "failed"
            issue, = info["issues"]
            async def recipients():
                return await h.store.submit(lambda c: [r[0] for r in c.execute(
                    "SELECT recipient_stream_id FROM v2_outbound_notices WHERE kind='review_due' ORDER BY rowid")])
            assert await recipients() == [B]
            await h.bind(B, C)
            await h.surface.reconcile_reviews(moment + timedelta(seconds=80))
            assert await recipients() == [B, C]
            denied = await h.rpc("review", B, recurring_id=rid, action="history")
            assert denied["error_code"] == "not_authorized"
            args = dict(subject=issue["subject"], revision=1, decision="recheck",
                        due=_iso(moment + timedelta(hours=1)), evidence="capacity reserved")
            reply = await h.rpc("review", C, recurring_id=rid, action="address", data=args)
            assert reply["due"] == args["due"]
            await h.surface.reconcile_reviews(moment + timedelta(minutes=10))
            assert await recipients() == [B, C]
            await h.surface.reconcile_reviews(moment + timedelta(minutes=61))
            assert await recipients() == [B, C, C]
            # Cross the next due deliberately. Repeated polls owe just one new notice.
            for minutes in (10, 11):
                await h.surface.reconcile_reviews(next_due + timedelta(minutes=minutes))
            info = await h.rpc("review", C, recurring_id=rid, action="history")
            missed, original = info["runs"]
            assert original["run"] == run["run"]
            assert original["reason"] == "commissioner_live_seat_limit"
            assert missed["run"] != run["run"] and missed["due"] == _iso(next_due)
            assert missed["state"] == "failed" and missed["reason"] == "late"
            assert await recipients() == [B, C, C, C]
    asyncio.run(go())


def test_an_admitted_capacity_failure_is_not_retried_and_the_review_owns_its_alert(tmp_path):
    from sessions import VerbError
    from test_recurring_failed_start import StoredOutcome
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            moment = datetime.now(timezone.utc)
            run = await fire(h, rid, moment)
            await set_next_due(h, rid, moment + timedelta(minutes=90))
            h.surface.spawnctl = StoredOutcome(h.store, reason="commissioner_live_seat_limit: after admission",
                                               type="spawn.error", error_code="commissioner_live_seat_limit")
            with pytest.raises(VerbError, match="dispatch indeterminate"):
                await h.surface._fire_schedule(run["schedule"])
            for seconds in (0, 65, 70):
                await h.surface.reconcile_reviews(moment + timedelta(seconds=seconds))
            failed, = (await history(h, rid))["runs"]
            assert (failed["schedule"], failed["state"]) == (run["schedule"], "failed")
            kinds = await h.store.submit(lambda c: [r[0] for r in c.execute("SELECT kind FROM v2_outbound_notices")])
            assert kinds == ["review_due"]
    asyncio.run(go())


def test_downtime_retains_all_checks_and_stale_authority_is_refused(tmp_path):
    from test_recurring_retirement import C
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            due = datetime.now(timezone.utc).replace(hour=11, minute=30, second=0, microsecond=0)
            await h.write_fixture("UPDATE v2_recurring_schedules SET next_fire_at_utc=?", (_iso(due),))
            now = due + timedelta(days=3, minutes=45)
            await h.surface.materialise_due_recurring(now=now)
            await h.surface.reconcile_reviews(now)
            await h.surface.reconcile_reviews(now)
            rows = (await history(h, rid))["runs"]
            assert len(rows) == 4 and all(r["state"] == "failed" for r in rows)
            assert not h.spawn.calls
            denied = await h.rpc("review", C, recurring_id=rid, action="history")
            assert denied["error_code"] == "not_authorized"
    asyncio.run(go())


@pytest.mark.parametrize("case", ["expired_output", "grant_wait", "queued", "prior_done", "progress", "late_poll", "late_launch", "conflict", "memory", "fleet", "clean", "gap", "stale", "parent", "lost_reply", "late", "lost_worker", "items"])
def test_real_dispatch_report_coverage_restart(tmp_path, case):
    from test_recurring_fd_authority import journey, due_occurrence, outcome, stop, FD_A
    import json
    async def go():
        store, runtime, pane, ctl, surface, fd, rid = await journey(tmp_path)
        try:
            await surface.initialize_reviews()
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_recurring_schedules SET parent_mode='assistant' WHERE recurring_id=?", (rid,)), c.commit()))
            async def parent():
                return FD_A
            surface.assistant_binding = parent
            await surface.recurring_update(fd.msg(FD_A, "schedule.recurring.update", recurring_id=rid,
                                                  account="third", reason=REASON))
            def request(action, **data):
                return surface.recurring_review(fd.msg(FD_A, "schedule.recurring.review",
                    recurring_id=rid, action=action, data=data))
            checks = {"memory": ["first-parent", "rotation"],
                      "fleet": ["priorities", "active-work", "changes", "desk-history"]}.get(case, ["changes"])
            previous, through = {"memory": ("a"*40+":agents/a.md", "b"*40+":agents/z.md"),
                                 "fleet": ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z")}.get(case, ("first", "next"))
            if case in ("memory", "expired_output", "grant_wait"):
                from test_recurring_schedule import operator_message
                await surface.recurring_review(operator_message("schedule.recurring.review", recurring_id=rid,
                    action="enroll", data=dict(position=previous, checks=checks, evidence="source",
                                                audience="operator", composite="localhost:assistant")))
                if case in ("expired_output","grant_wait"):
                    import thread_tags
                    await store.submit(lambda c: (c.executemany(
                        "INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)",
                        [(thread_tags.APPEND_V2,"on"), (thread_tags.LEGACY_CUTOFF,"on"),
                         (thread_tags.PROTECTED_HOME,"on")]), c.commit()))
                    async def grant():
                        return await surface.recurring_review(operator_message("schedule.recurring.review",
                            recurring_id=rid, action="grant", data=dict(enabled=True,
                            composite="localhost:assistant", evidence="pilot confirmation")))
                    if case == "expired_output":
                        await grant()
            else:
                await request("enroll", position=previous, checks=checks, evidence="source")
            occ = await due_occurrence(store, surface, rid)
            # The one-hour timeout probes can cross midnight and expire a second daily run.
            next_due = datetime.now(timezone.utc) + timedelta(days=1)
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_recurring_schedules SET next_fire_at_utc=? WHERE recurring_id=?",
                (_iso(next_due), rid)), c.commit()))
            assert (await surface.recurring_inventory())[0]["loop_run"]["state"] == "scheduled"
            from test_codex_ssh_free_readiness import EventProof
            class Proof:
                async def wait_for_initial_user_event(self, stream_id, *, expected_text, timeout_s):
                    assert expected_text.startswith(f"[from {FD_A}]")
                    assert "native user prompt" in expected_text
                    brief = json.loads(expected_text.splitlines()[-1])
                    assert brief["previous"] == previous and brief["required"] == checks
                    return EventProof("proven", stream_id, 0, event_id=1)
            ctl.submission_proof = Proof()
            await surface._fire_schedule(occ["schedule_id"])
            if case == "late_launch":
                await store.submit(lambda c: (c.execute("UPDATE review_runs SET launch_by=due"), c.commit()))
                await surface.reconcile_reviews()
                assert (await request("history"))["runs"][0]["reason"] == "launch_timeout"
                return
            if case == "lost_reply":
                # Recovery found the durable spawn exchange, without the RPC reply.
                await store.submit(lambda c: (c.execute("""UPDATE v2_schedule_dispatches
                    SET outcome_at='2099-01-01T00:00:00Z',evidence_json='{"recovered":true}',prompt_delivery_status=NULL"""), c.commit()))
            await surface.reconcile_reviews()
            run, = (await request("history"))["runs"]
            assert run["state"] == "running", run
            if case == "lost_reply":
                assert run["started"] < run["launch_by"]
            if case == "late":
                await surface.reconcile_reviews(datetime.now(timezone.utc) + timedelta(hours=1))
            if case == "lost_worker":
                await store.mark_closed(*run["child"].split(":", 1),
                    closed_at=_iso(datetime.now(timezone.utc)), pane_status="pane_dead")
                await surface.reconcile_reviews()
                latest = await request("history")
                assert latest["runs"][0]["reason"] == "worker_lost"
                assert latest["config"]["position"] == "first"
                return
            rid_report = str(uuid.uuid4())
            items = [dict(key="one", summary="Finding", evidence="reference")] if case in ("items","memory","fleet","expired_output","grant_wait") else []
            detail = dict(run=run["run"], previous=previous, position=through, checked=checks,
                          missing=["file"] if case == "gap" else [], clean=not items, items=items)
            if case in ("stale", "parent"):
                # Simulate unrelated historical evidence, which must be ignored.
                await store.submit(lambda c: (c.execute("""INSERT INTO v2_reports(
                    report_id,from_stream_id,session_generation,to_stream_id,status,details,ingested_at,created_at)
                    VALUES(?,?,?,?,'done',?,?,0)""", (rid_report, run["child"],
                    "old" if case == "stale" else run["generation"], "foreign" if case == "parent" else FD_A,
                    json.dumps({"review": detail}), _iso(datetime.now(timezone.utc)))), c.commit()))
            else:
                from ledger import Ledger
                ledger = Ledger(store, sessions=surface.sessions)
                msg = dict(report_id=rid_report, from_stream_id=run["child"], msg_id=0, status="done",
                           summary="Reviewed the disposable item.", findings=[], no_findings=True,
                           next_action="Desk reads the result.", details={"review": detail},
                           _auth_context=dict(token_verified=True, stream_id=run["child"],
                                              session_generation=run["generation"]))
                if case == "progress":
                    await ledger.report(dict(msg, status="progress", report_id=str(uuid.uuid4())))
                    await surface.reconcile_reviews()
                    assert (await request("history"))["runs"][0]["state"] == "running"
                await ledger.report(msg)
                await ledger.report(msg)
                if case == "conflict":
                    await ledger.report(dict(msg, report_id=str(uuid.uuid4())))
                if case in ("late_poll", "queued"):
                    # The queued case starts ingestion in time. Both commit late.
                    late = datetime.now(timezone.utc)+timedelta(hours=1)
                    await store.submit(lambda c: (c.execute(
                        """UPDATE v2_reports SET created_at=?,ingested_at=CASE WHEN ? THEN ? ELSE ingested_at END
                           WHERE report_id=?""", (late.timestamp(),case=="late_poll",_iso(late),rid_report)), c.commit()))
            if case == "expired_output":
                # Recreate the previous release's accepted but unreceipted obligation.
                await surface.reconcile_reviews()
                def previous_output(c):
                    c.execute("""UPDATE review_outputs SET receipt=NULL,recorded=NULL,
                        publication='loop-review:'||run WHERE rule=?""",(rid,))
                    c.execute("UPDATE review_runs SET state='running',finished=NULL WHERE rule=?",(rid,))
                    c.commit()
                await store.submit(previous_output)
            await surface.initialize_reviews()
            if case == "grant_wait":
                from sessions import VerbError
                with pytest.raises(VerbError):
                    await grant()
                await surface.reconcile_reviews()
                assert (await grant())["granted"]
                assert (await request("history"))["runs"][0]["receipt"] == rid_report
                assert not (await request("findings"))["pending"]
                return
            if case in ("prior_done", "expired_output"):
                due = datetime.now(timezone.utc) + timedelta(days=int(case=="expired_output"))
                await store.mark_closed(*run["child"].split(":", 1), closed_at=_iso(due), pane_status="pane_dead")
                await store.submit(lambda c: (c.execute(
                    "UPDATE v2_recurring_schedules SET next_fire_at_utc=?", (_iso(due),)), c.commit()))
                await surface.materialise_due_recurring(now=due)
                newer, older = (await request("history"))["runs"]
                if case == "expired_output":
                    assert older["state"] == "failed" and older["reason"] == "publication_timeout"
                    output, = (await request("findings"))["pending"]
                    assert output["publication"] == "loop-review:" + older["run"]
                else:
                    assert older["state"] == "completed"
                assert newer["state"] == "scheduled" and newer["position"] == through
                return
            await surface.reconcile_reviews()
            await surface.reconcile_reviews()
            if case in ("stale", "parent"):
                await surface.reconcile_reviews(datetime.now(timezone.utc) + timedelta(hours=1))
            if case == "conflict":
                assert (await request("history"))["runs"][0]["reason"] == "conflicting_reports"
                return
            if case in ("late", "late_poll", "queued"):
                assert (await request("history"))["config"]["position"] == "first"
                await request("address", subject=run["run"], decision="recovered",
                              revision=1, report=rid_report, evidence="reviewed late receipt")
            info = await request("history")
            gap = case in ("gap", "stale", "parent")
            assert info["config"]["position"] == (previous if gap else through)
            if case in ("memory", "fleet"):
                assert info["runs"][0]["covered_through"] == through
                assert info["runs"][0]["receipt"] == rid_report
                await fd.open(FD_A)
                await store.recover_assistant_binding(name=fd.composite.env_config.name, target_stream_id=FD_A)
                await surface.reconcile_reviews()
                assert await store.read_feature(lambda c: c.execute(
                    "SELECT count(*) FROM v2_outbound_notices WHERE kind='review_due'").fetchone()[0]) == 2
                await pilot_cli(tmp_path, store, surface, FD_A, rid)
            assert info["runs"][0]["state"] == ("failed" if gap or case in ("late", "late_poll", "queued") else "completed")
            if items:
                assert {i["reason"] for i in info["issues"]} == {
                    "decision_due", "private_findings"}
            else:
                assert len(info["issues"]) == int(gap)
            assert bool(info["runs"][0]["report"]) == (case not in ("stale", "parent"))
            assert pane.launches == 1
        finally:
            await stop(store, ctl)
    asyncio.run(go())


def test_restart_without_dispatch_or_poll_groups_missed_checks(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            due = datetime(2026, 12, 21, 11, 30, tzinfo=timezone.utc)
            await h.write_fixture("UPDATE v2_recurring_schedules SET next_fire_at_utc=?", (_iso(due),))
            await h.surface.initialize_reviews()
            await h.surface.reconcile_reviews(due + timedelta(seconds=299))
            assert not (await history(h, rid))["runs"]
            now = due + timedelta(days=3, minutes=6)
            for _ in range(2):
                await h.surface.reconcile_reviews(now)
            info = await history(h, rid)
            assert len(info["runs"]) == 4
            assert len(info["issues"]) == 1
            assert await h.store.submit(lambda c: c.execute("SELECT count(*) FROM v2_schedule_dispatches").fetchone()[0]) == 0
            assert not h.spawn.calls
    asyncio.run(go())


def test_pause_after_materialization_blocks_launch(tmp_path):
    from test_recurring_schedule import operator_message
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            run = await fire(h, rid, datetime.now(timezone.utc))
            await h.surface.recurring_pause(operator_message("schedule.recurring.pause", recurring_id=rid))
            from sessions import VerbError
            with pytest.raises(VerbError, match="dispatch failed"):
                await h.surface._fire_schedule(run["schedule"])
            await h.surface.reconcile_reviews()
            assert not h.spawn.calls
            assert (await history(h, rid))["runs"][0]["state"] == "failed"
    asyncio.run(go())


@pytest.mark.parametrize("polled", [True, False])
def test_review_notices_go_to_current_desk_only(tmp_path, polled):
    from test_outbound_notices import _RecordingComms, _config
    from test_recurring_retirement import C
    from outbound_notices import OutboundNoticeQueue
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            comms = _RecordingComms()
            queue = OutboundNoticeQueue(h.store, comms, config=_config())
            await h.surface.initialize_reviews(queue)
            now = datetime.now(timezone.utc)
            await h.write_fixture("UPDATE v2_recurring_schedules SET next_fire_at_utc=?",
                                  (_iso(now - timedelta(minutes=15)),))
            await h.surface.reconcile_reviews(now)
            await h.bind(B, C)
            if polled:
                await h.surface.reconcile_reviews(now)
            rows = await h.store.read_feature(lambda c: [r[0] for r in c.execute(
                "SELECT notice_id FROM v2_outbound_notices WHERE kind='review_due' ORDER BY rowid")])
            assert len(rows) == 1 + int(polled)
            await queue.deliver_now(rows[0])
            assert not comms.calls
            await h.bind(C, B)
            await h.surface.reconcile_reviews(now)
            await queue.deliver_now(rows[0])
            assert len(comms.calls) == 1
            await h.bind(B, C)
            await h.surface.reconcile_reviews(now)
            rows = await h.store.read_feature(lambda c: [r[0] for r in c.execute(
                "SELECT notice_id FROM v2_outbound_notices WHERE kind='review_due' ORDER BY rowid")])
            await queue.deliver_now(rows[1])
            assert len(comms.calls) == 2
            sent, _ = comms.calls[-1]
            assert sent["_notification_answer_generation"] == h.rows[C]["session_generation"]
            assert "_front_desk_wake_token" in sent
            assert rid in str(sent)
    asyncio.run(go())


def test_rotation_survives_missed_monday_and_rearm(tmp_path):
    import json
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h, monday="rotation")
            due = datetime(2026, 12, 21, 11, 30, tzinfo=timezone.utc)
            await h.write_fixture("UPDATE v2_recurring_schedules SET next_fire_at_utc=?", (_iso(due),))
            await h.surface.reconcile_reviews(due + timedelta(minutes=10))
            run = await fire(h, rid, due + timedelta(days=1))
            assert json.loads(run["checks"]) == ["changes", "rotation"]
            assert (await history(h, rid))["config"]["position"] == "first"
            assert "position" not in (await h.rpc("get", recurring_id=rid))["recurring"]["loop_run"]
    asyncio.run(go())


def test_history_paging_bounded_backfill_across_dst_and_rollback(tmp_path):
    from window_schedule import WindowSchedule
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            due = datetime(2026, 10, 1, 16, 30, tzinfo=timezone.utc)
            end = due + timedelta(days=60, hours=2)
            await h.write_fixture("""UPDATE v2_recurring_schedules SET next_fire_at_utc=?,
                recurrence_json=json_set(recurrence_json,'$.tz','America/Chicago')""", (_iso(due),))
            for _ in range(4):
                await h.surface.reconcile_reviews(end)
            page = await history(h, rid)
            assert len(page["runs"]) == 50 and len(page["issues"]) == 1
            rest = await h.rpc("review", recurring_id=rid, action="history", data={"before":page["before"]})
            dues = {r["due"] for r in page["runs"] + rest["runs"]}
            assert len(dues) == 61
            assert "2026-11-01T17:30:00.000000Z" in dues
            # A reader without the feature continues to read the old contract.
            h.surface.reviews_ready = False
            row, = await WindowSchedule.recurring_inventory(h.surface)
            assert "loop_run" not in row and row["next_fire_at_utc"] > _iso(end)
            await h.surface.initialize_reviews()
            assert (await history(h, rid))["runs"] == page["runs"]
    asyncio.run(go())


def test_unknown_admission_and_unbound_parent_never_relaunch(tmp_path):
    from test_recurring_schedule import operator_message
    from sessions import VerbError
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            moment = datetime.now(timezone.utc)
            run = await fire(h, rid, moment)
            await h.write_fixture("UPDATE v2_schedules SET state='indeterminate' WHERE schedule_id=?",
                                  (run["schedule"],))
            await h.surface.reconcile_reviews(moment + timedelta(minutes=2))
            with pytest.raises(VerbError, match="prior_launch_unconfirmed"):
                await h.surface.recurring_run(operator_message("schedule.recurring.run", recurring_id=rid))
            await h.rpc("review", recurring_id=rid, action="address", data=dict(
                subject=run["run"], revision=1, decision="dismissed", evidence="no reminder"))
            with pytest.raises(VerbError, match="prior_launch_unconfirmed"):
                await h.surface.recurring_run(operator_message("schedule.recurring.run", recurring_id=rid))
            h.surface.assistant_binding = None
            with pytest.raises(VerbError, match="parent_unbound"):
                await h.surface.recurring_run(operator_message("schedule.recurring.run", recurring_id=rid))
            assert not h.spawn.calls
            info = await history(h, rid)
            assert len(info["runs"]) == 4 and all(r["state"] == "failed" for r in info["runs"])
    asyncio.run(go())


def test_same_account_prompt_cutover_retire_and_restore(tmp_path):
    from test_recurring_schedule import operator_message

    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, parent="assistant", account="first")
            await h.rpc("update", recurring_id=rid, account="second", reason=REASON)
            await h.surface.initialize_reviews()

            async def call(action, **values):
                return await getattr(h.surface, "recurring_"+action)(
                    operator_message("schedule.recurring."+action, recurring_id=rid, **values))

            await call("pause")
            from sessions import VerbError
            # An ordinary prompt edit still requires normal launch credentials.
            with pytest.raises(VerbError, match="current launch owner"):
                await call("update", initial_prompt="Unenrolled edit")
            await h.surface.recurring_review(operator_message("schedule.recurring.review",
                recurring_id=rid, action="enroll", data=dict(position="first", checks=["range"], evidence="baseline")))
            await call("update", initial_prompt="Review the exact source range")
            await call("resume")
            await call("pause")
            await call("update", initial_prompt="Original prompt")
            await h.surface.recurring_review(operator_message("schedule.recurring.review",
                recurring_id=rid, action="retire", data={}))
            with pytest.raises(VerbError, match="current launch owner"):
                await call("update", initial_prompt="Retired edit")
            row = await h.store.read_feature(lambda c: c.execute(
                "SELECT account, json_extract(account_owner_json,'$.kind') FROM v2_recurring_schedules").fetchone())
            assert tuple(row) == ("second", "front_desk")
    asyncio.run(go())


def test_manual_identity_is_per_rule_and_replay_survives_delete(tmp_path):
    from sessions import VerbError
    from test_recurring_schedule import operator_message

    async def go():
        async with fd_harness(tmp_path) as h:
            ids = [await foreign(h, parent="assistant", account="first", closed=False) for _ in range(2)]
            await h.surface.initialize_reviews()
            async def parent():
                return B
            h.surface.assistant_binding = parent
            key = str(uuid.uuid4())
            refusal = str(uuid.uuid4())
            for rid in ids:
                await h.rpc("update", recurring_id=rid, account="second", reason=REASON)
                assert (await h.rpc("review", recurring_id=rid, action="enroll", data={
                    "position":"start","checks":["range"],"evidence":"seed"}))["enrolled"]
                msg = operator_message("schedule.recurring.run", recurring_id=rid, request_id=key)
                admitted = await h.surface.recurring_run(msg)
                with pytest.raises(VerbError) as exc:
                    await h.surface.recurring_run(dict(msg, request_id=refusal))
                assert exc.value.extra["state"] == "failed" and exc.value.extra["run"]
                with pytest.raises(VerbError, match="reconcile"):
                    await h.surface.recurring_delete(operator_message("schedule.recurring.delete", recurring_id=rid))
                await h.write_fixture("UPDATE v2_schedules SET state='failed' WHERE schedule_id=?",
                                      (admitted["schedule_id"],))
                await h.surface.reconcile_reviews()
                await h.surface.recurring_delete(operator_message("schedule.recurring.delete", recurring_id=rid))
                assert await h.surface.recurring_run(msg) == admitted
                with pytest.raises(VerbError) as replay:
                    await h.surface.recurring_run(dict(msg, request_id=refusal))
                assert replay.value.extra == exc.value.extra
    asyncio.run(go())


async def pilot_cli(tmp_path, store, surface, actor, rid):
    """Read a real dispatched result through the authenticated loopback CLI."""
    from main import assemble_server
    import json
    import os
    from pathlib import Path
    import sys
    server = assemble_server(host="127.0.0.1", port=0, store=store, sessions=surface.sessions, local_host="localhost")
    server.window_schedule = surface
    server.handlers.update(surface.wire_handlers())
    port = await server.bind()
    try:
        services = Path(__file__).resolve().parents[2]
        env = dict(HOME=str(tmp_path), PATH=os.environ["PATH"], LANG="C.UTF-8",
                   AGENT_ORCH_WS_URL=f"ws://127.0.0.1:{port}", AGENT_ORCH_TOKEN="",
                   AGENT_ORCH_STREAM_ID=actor, AGENT_ORCH_STREAM_TOKEN=actor, AGENT_ORCH_HOST_ID="localhost",
                   PYTHONPATH=os.pathsep.join([str(services / "agent-orch"), str(services)]))
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli",
            "schedule", "recurring", "review", rid, "findings", env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 15)
            assert proc.returncode == 0, (out, err)
            result = json.loads(out)
            assert len(result["findings"]) == 1 and result["pending"] == []
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.communicate()
    finally:
        await server.close()


def test_manual_receipts_survive_enrollment_in_both_directions(tmp_path):
    from sessions import VerbError
    from test_recurring_schedule import operator_message

    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, parent="assistant", account="first")
            await h.rpc("update", recurring_id=rid, account="second", reason=REASON)
            await h.surface.initialize_reviews()
            async def parent():
                return B
            h.surface.assistant_binding = parent

            async def finish(msg):
                result = await h.surface.recurring_run(msg)
                await h.write_fixture("UPDATE v2_schedules SET state='failed' WHERE schedule_id=?",
                                      (result["schedule_id"],))
                await h.surface.reconcile_reviews()
                return result

            async def switch(action):
                await h.surface.recurring_pause(operator_message("schedule.recurring.pause", recurring_id=rid))
                await h.surface.recurring_review(operator_message("schedule.recurring.review", recurring_id=rid,
                    action=action, data=dict(position="seed", checks=["range"], evidence="source")))
                await h.surface.recurring_resume(operator_message("schedule.recurring.resume", recurring_id=rid))

            old = operator_message("schedule.recurring.run", recurring_id=rid)
            first = await finish(old)
            await switch("enroll")
            assert await h.surface.recurring_run(old) == first
            with pytest.raises(VerbError, match="different operation"):
                await h.surface.recurring_run(dict(old, changed=True))
            new = operator_message("schedule.recurring.run", recurring_id=rid)
            second = await finish(new)
            assert first["schedule_id"] != second["schedule_id"]
            await switch("retire")
            assert await h.surface.recurring_run(new) == second
            with pytest.raises(VerbError, match="different input"):
                await h.surface.recurring_run(dict(new, changed=True))
            assert await h.store.read_feature(lambda c: c.execute(
                "SELECT count(*) FROM v2_schedules").fetchone()[0]) == 2
    asyncio.run(go())


def test_duplicate_gap_cannot_rearm_a_completed_rotation(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h, monday="rotation")
            due = datetime(2026, 12, 21, 11, 30, tzinfo=timezone.utc)
            now = due + timedelta(minutes=10)
            await set_next_due(h, rid, due)
            await h.surface.reconcile_reviews(now)
            before = await history(h, rid)
            assert before["config"]["rotation_due"] == 1
            # Simulate a completed rotation followed by restore of an old schedule pointer.
            await h.write_fixture("UPDATE review_rules SET rotation_due=0 WHERE rule=?", (rid,))
            await set_next_due(h, rid, due)
            await h.surface.reconcile_reviews(now)
            after = await history(h, rid)
            assert before["runs"] == after["runs"] and before["issues"] == after["issues"]
            assert after["config"]["rotation_due"] == 0
    asyncio.run(go())


def test_invalid_recurrence_does_not_block_another_review(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            broken = await enrolled(h)
            await h.open(OTHER)
            healthy = await enrolled(h)
            due = datetime(2026, 12, 21, 11, 30, tzinfo=timezone.utc)
            now = due + timedelta(minutes=15)
            for rid in (broken, healthy):
                await set_next_due(h, rid, due)
            await h.write_fixture("UPDATE v2_recurring_schedules SET recurrence_json=? WHERE recurring_id=?",
                                  ('{"tz":"UTC"}', broken))
            for n in (0, 1):
                await h.surface.reconcile_reviews(now + timedelta(seconds=n))
            bad = await history(h, broken)
            assert not bad["runs"] and (await h.row(broken))["next_fire_at_utc"] == _iso(due)
            problem, = bad["issues"]
            assert problem["reason"] == "invalid_review_record" and problem["notified"]
            missed, = (await history(h, healthy))["runs"]
            assert missed["due"] == _iso(due) and missed["reason"] == "late"
    asyncio.run(go())


def test_invalid_run_and_notice_do_not_undo_other_failures(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            first = await enrolled(h)
            await h.open(OTHER)
            second = await enrolled(h)
            now = datetime.now(timezone.utc)
            pending = await fire(h, first, now)
            await set_next_due(h, first, now + timedelta(days=1))
            await set_next_due(h, second, now + timedelta(days=1))
            # Malformed time must not strand another rule's notice in the same tick.
            await h.write_fixture("UPDATE review_runs SET state='running',report='bad',started='bad' WHERE run=?",
                                  (pending["run"],))
            await h.write_fixture("INSERT INTO review_outputs(run,rule) VALUES(?,?)", (pending["run"], first))
            await h.write_fixture("INSERT INTO review_issues(subject,rule,reason,due) VALUES('one',?,'late',?)",
                                  (second, _iso(now)))
            await h.surface.reconcile_reviews(now)
            issue, = (await history(h, first))["issues"]
            assert issue["reason"] == "invalid_review_record" and issue["notified"]
            other, = (await history(h, second))["issues"]
            assert other["notified"]
            await h.write_fixture("UPDATE review_issues SET reason='changed',notified=NULL WHERE subject='one'")
            await h.write_fixture("INSERT INTO review_issues(subject,rule,reason,due) VALUES('two',?,'late',?)",
                                  (second, _iso(now)))
            await h.surface.reconcile_reviews(now)
            issues = {i["subject"]: i for i in (await history(h, second))["issues"]}
            assert not issues["one"]["notified"] and issues["two"]["notified"]
    asyncio.run(go())


@pytest.mark.parametrize("fault", ["metadata", "conflict"])
def test_review_notice_continuation_across_restart(tmp_path, fault):
    async def go():
        async with fd_harness(tmp_path) as h:
            first = await enrolled(h)
            await h.open(OTHER)
            second = await enrolled(h)
            now = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
            for rid in (first, second):
                await set_next_due(h, rid, now + timedelta(days=1))

            async def add(rid, subject, due):
                await h.write_fixture("""INSERT INTO review_issues(subject,rule,reason,due)
                    VALUES(?,?,'late',?)""", (subject, rid, _iso(due)))

            for i in range(16):
                await add(first, f"old-{i:02}", now)
            await h.surface.reconcile_reviews(now)
            initial = (await history(h, first))["issues"]
            assert len(initial) == 16 and all(row["notified"] for row in initial)
            if fault == "metadata":
                await h.write_fixture("UPDATE v2_outbound_notices SET metadata='{}' WHERE kind='review_due'")
            else:
                await h.write_fixture("UPDATE review_issues SET reason='changed',notified=NULL WHERE rule=?", (first,))
            later = now + timedelta(seconds=1)
            await add(first, "same-rule", later)
            await add(second, "other-rule", later)
            for i in range(4):
                await h.surface.initialize_reviews()
                await h.surface.reconcile_reviews(later + timedelta(seconds=i))
            peers = await h.store.read_feature(lambda c: [tuple(row) for row in c.execute(
                """SELECT episode_id, recipient_stream_id FROM v2_outbound_notices
                   WHERE kind='review_due' AND episode_id IN ('same-rule','other-rule') ORDER BY episode_id""")])
            assert peers == [("other-rule", B), ("same-rule", B)]
            faults = [x for x in (await history(h, first))["issues"] if x["reason"] == "invalid_review_record"]
            assert len(faults) == 1 and faults[0]["notified"]
            assert await h.store.read_feature(lambda c: c.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE kind='review_due'").fetchone()[0]) == 19
    asyncio.run(go())


def test_review_diagnostic_after_recovery_preserves_prior_disposition(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            original = (await h.row(rid))["recurrence_json"]
            due = datetime(2026, 12, 21, 11, 30, tzinfo=timezone.utc)
            now = due + timedelta(minutes=15)
            await set_next_due(h, rid, due)

            async def reconcile(value, at):
                await h.write_fixture("UPDATE v2_recurring_schedules SET recurrence_json=? WHERE recurring_id=?",
                                      (value, rid))
                await h.surface.reconcile_reviews(at)
                await h.surface.reconcile_reviews(at + timedelta(seconds=1))
                return [r for r in (await history(h, rid))["issues"] if r["reason"] == "invalid_review_record"]

            broken = '{"tz":"UTC"}'
            first, = await reconcile(broken, now)
            assert first["notified"]
            await reconcile(original, now + timedelta(seconds=2))
            reply = await h.rpc("review", recurring_id=rid, action="address", data=dict(
                subject=first["subject"], revision=first["revision"], decision="recovered", evidence="restored"))
            assert reply["due"] is None
            second, = await reconcile(broken, now + timedelta(days=1))
            assert second["subject"] != first["subject"] and second["notified"]
            assert first["notified"] != second["notified"]
            prior, = (await h.rpc("review", recurring_id=rid, action="history",
                                  data=dict(subject=first["subject"])))["issues"]
            assert prior["due"] is None and "restored" in prior["disposition"]
    asyncio.run(go())
