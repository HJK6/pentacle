"""One dead or failing advisor request never stops the requests after it."""
import asyncio
import dataclasses
import json
import logging
import sqlite3
import time

import pytest

from advisor_sessions import HARD_DENIAL
from test_advisor_sessions import session_rig
from test_assistant_lane_rulings import ROOT

pytestmark = pytest.mark.usefixtures("ruling_spec_root")


def served(h):
    return {call["request_id"].split(":")[1] for call in h.calls}


async def failed_attempt(h, rid, attempt, ended_at, reason="spawn_refused"):
    def op(c):
        with c:
            c.execute("INSERT INTO v2_advisor_sessions (ruling_request_id,attempt,stream_id,generation,"
                      "guidelines_identity,started_at,ended_at,end_reason,failed,payload) "
                      "VALUES (?,?,?,?,'g',?,?,?,1,'{}')",
                      (rid, attempt, f"fixture-chat:advisor-dead-{attempt}", f"dead-{attempt}",
                       ended_at - 60, ended_at, reason))
    await h.store.submit(op)


async def notices(h, rid=None):
    return await h.store.submit(lambda c: [dict(r) for r in c.execute(
        "SELECT notice_id, recipient_stream_id, body, metadata FROM v2_outbound_notices "
        "WHERE notice_id LIKE ? ORDER BY rowid", (f"advisor-session-failed:{rid or ''}%",))])


async def active(h):
    return await h.store.submit(lambda c: c.execute(
        "SELECT count(*) FROM v2_advisor_sessions WHERE ended_at IS NULL").fetchone()[0])


def test_third_failure_raises_nothing_and_later_covered_requests_are_served(monkeypatch, caplog):
    async def go():
        async with session_rig(monkeypatch, ("advice", "session_close")) as h:
            dead = await h.request("dead")
            rid = dead["ruling_request_id"]
            now = time.time()
            for attempt in (1, 2):
                await failed_attempt(h, rid, attempt, now - 2000)
            await h.r.advisor_sessions.failed_notice(dead)  # Sent after the second failure.
            await failed_attempt(h, rid, 3, now - 10)
            close = await h.request("close", action="session_close", covered=False)
            later = [await h.request("later-1"), await h.request("later-2")]
            with caplog.at_level(logging.ERROR):
                await h.tick()
            # The lane tick logs and swallows an advisor tick error, so the base shows it only here.
            conflicts = [r for r in caplog.records if "outbound_notice_conflict" in str(r.exc_info and r.exc_info[1])]
            expected = {close["ruling_request_id"], *(row["ruling_request_id"] for row in later)}
            assert (served(h), conflicts) == (expected, [])
            [notice] = await notices(h, rid)
            assert notice["recipient_stream_id"] == ROOT
            attempts = json.loads(notice["body"].split("] ", 1)[1])["attempts"]
            assert [a["attempt"] for a in attempts] == [2, 1]  # The first notice is left as it was.
    asyncio.run(go())


def test_error_before_reservation_is_logged_once_and_retried(monkeypatch, caplog):
    async def go():
        async with session_rig(monkeypatch) as h:
            broken = await h.request("broken")
            rows = [await h.request("next-1"), await h.request("next-2")]
            sessions = h.r.advisor_sessions
            start, tries = sessions._start, []

            async def flaky(request, attempt):
                if request["ruling_request_id"] == broken["ruling_request_id"] and len(tries) < 2:
                    tries.append(attempt)
                    raise RuntimeError("fixture start failure")
                return await start(request, attempt)
            monkeypatch.setattr(sessions, "_start", flaky)
            with caplog.at_level(logging.ERROR, logger="advisor_sessions"):
                await h.tick()
                assert served(h) == {row["ruling_request_id"] for row in rows}
                await h.tick()
            logged = [r for r in caplog.records if broken["ruling_request_id"] in r.getMessage()]
            assert len(logged) == 1 and len(tries) == 2  # Retried on the next pass, logged once.
            await h.tick()
            assert broken["ruling_request_id"] in served(h)
            assert not sessions.failing
    asyncio.run(go())


def test_error_after_reservation_never_exceeds_the_slot_limit(monkeypatch):
    async def go():
        async with session_rig(monkeypatch) as h:
            rows = [await h.request(f"slot-{i}") for i in range(6)]
            sessions = h.r.advisor_sessions
            start = sessions._start

            async def reserved_then_failed(request, attempt):
                await start(request, attempt)
                if request["ruling_request_id"] == rows[0]["ruling_request_id"]:
                    raise RuntimeError("fixture failure after reservation")
            monkeypatch.setattr(sessions, "_start", reserved_then_failed)
            await h.tick()
            assert await active(h) == 4
            assert served(h) == {row["ruling_request_id"] for row in rows[:4]}
    asyncio.run(go())


def test_reconcile_error_on_one_record_leaves_the_rest_served(monkeypatch, caplog):
    async def go():
        async with session_rig(monkeypatch) as h:
            first = await h.request("first")
            await h.tick()
            sessions = h.r.advisor_sessions
            reconcile = sessions._reconcile

            async def broken(record, now):
                if record["ruling_request_id"] == first["ruling_request_id"]:
                    raise RuntimeError("fixture reconcile failure")
                return await reconcile(record, now)
            monkeypatch.setattr(sessions, "_reconcile", broken)
            waiting = await h.request("waiting")
            with caplog.at_level(logging.ERROR, logger="advisor_sessions"):
                await h.tick()
            assert waiting["ruling_request_id"] in served(h)
            assert any(first["ruling_request_id"] in r.getMessage() for r in caplog.records)
    asyncio.run(go())


def test_unreadable_store_after_an_error_ends_the_pass(monkeypatch):
    async def go():
        async with session_rig(monkeypatch) as h:
            rows = [await h.request(f"store-{i}") for i in range(3)]
            sessions = h.r.advisor_sessions
            serve, submit = sessions._serve, h.store.submit
            failed = []

            async def broken(row, now, history):
                if row["ruling_request_id"] == rows[0]["ruling_request_id"]:
                    failed.append(True)
                    raise sqlite3.OperationalError("fixture store failure")
                return await serve(row, now, history)

            async def unreadable(fn, *args, **kwargs):
                if failed and getattr(fn, "__name__", "") == "capacity":
                    raise sqlite3.OperationalError("database disk image is malformed")
                return await submit(fn, *args, **kwargs)
            monkeypatch.setattr(sessions, "_serve", broken)
            monkeypatch.setattr(h.store, "submit", unreadable)
            with pytest.raises(sqlite3.OperationalError, match="malformed"):
                await sessions.tick()
            assert h.calls == []
    asyncio.run(go())


def test_cancellation_passes_through(monkeypatch):
    async def go():
        async with session_rig(monkeypatch) as h:
            rows = [await h.request(f"cancel-{i}") for i in range(2)]
            sessions = h.r.advisor_sessions

            async def cancelled(row, now, history):
                raise asyncio.CancelledError()
            monkeypatch.setattr(sessions, "_serve", cancelled)
            with pytest.raises(asyncio.CancelledError):
                await sessions.tick()
            assert h.calls == [] and not sessions.failing
            assert len(rows) == 2
    asyncio.run(go())


def test_settled_request_leaves_the_failing_record(monkeypatch):
    async def go():
        async with session_rig(monkeypatch) as h:
            row = await h.request("settles")
            sessions = h.r.advisor_sessions

            async def broken(request, attempt):
                raise RuntimeError("fixture start failure")
            monkeypatch.setattr(sessions, "_start", broken)
            await h.tick()
            assert ("serve", row["ruling_request_id"]) in sessions.failing
            await h.store.submit(lambda c: (c.execute(
                "UPDATE v2_assistant_lane_rulings SET state='denied' WHERE ruling_request_id=?",
                (row["ruling_request_id"],)), c.commit()))
            await h.tick()
            assert not sessions.failing
    asyncio.run(go())


def test_desk_with_a_new_generation_gets_its_own_notice(monkeypatch):
    async def go():
        async with session_rig(monkeypatch) as h:
            row = await h.request("desk-generation")
            rid = row["ruling_request_id"]
            await h.r.advisor_sessions.failed_notice(row)
            composite = h.server.assistant_composite
            composite.config = dataclasses.replace(composite.config, direct_primary_generation="desk-generation-2")
            await h.r.advisor_sessions.failed_notice(row)
            await h.r.advisor_sessions.failed_notice(row)
            sent = await notices(h, rid)
            assert [(n["recipient_stream_id"], json.loads(n["metadata"])["authority_generation"]) for n in sent] == [
                (ROOT, h.root["session_generation"]), (ROOT, "desk-generation-2")]
    asyncio.run(go())


def test_notice_moved_to_another_recipient_does_not_raise(monkeypatch):
    async def go():
        async with session_rig(monkeypatch) as h:
            row = await h.request("readdressed")
            rid = row["ruling_request_id"]
            await h.r.advisor_sessions.failed_notice(row)
            await h.store.submit(lambda c: (c.execute(
                "UPDATE v2_outbound_notices SET recipient_stream_id='fixture-other:desk' WHERE notice_id LIKE ?",
                (f"advisor-session-failed:{rid}%",)), c.commit()))
            await failed_attempt(h, rid, 1, time.time())
            await h.r.advisor_sessions.failed_notice(row)
            assert [n["recipient_stream_id"] for n in await notices(h, rid)] == ["fixture-other:desk"]
    asyncio.run(go())


def test_permanent_denial_after_two_ordinary_failures_is_reported_once(monkeypatch):
    async def go():
        async with session_rig(monkeypatch) as h:
            row = await h.request("denied-later")
            rid = row["ruling_request_id"]
            now = time.time()
            for attempt in (1, 2):
                await failed_attempt(h, rid, attempt, now - 10)
            await h.tick()
            await failed_attempt(h, rid, 3, now - 5, HARD_DENIAL + "account_pool_blocked")
            for _ in range(3):
                await h.tick()
            sent = await notices(h, rid)
            assert [n["notice_id"].split(":")[2] for n in sent] == ["failed", "denied"]
            assert sent[1]["body"].startswith("[Advisor session denied]")
            assert h.calls == []
    asyncio.run(go())
