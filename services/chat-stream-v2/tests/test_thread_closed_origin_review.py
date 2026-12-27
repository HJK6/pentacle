"""The desk can review proven ordinary Chat history after a hidden lead takes over."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

import test_send_semantics
import thread_chat
import thread_direct
import thread_remaining
import thread_review_events as events
import thread_tags as tags
from _shared.notifications_store import NotificationStore
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_lead_resume import resume
from test_thread_overlap import restart
from test_thread_plus_manual import Pane, die, seat
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_review import reviewed, switch
from test_thread_rolling import enable as enable_rolling
from test_thread_spawn import (SPAWN, SpawnCtl, _native_machine, choice, clients, enable,
                               install_transcript, native_event, operator, prepare)
from v2_runtime import iso_now

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def run_closed_origin(tmp_path, monkeypatch, verify, *, unclassified=False):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "review.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        pane, machine = Pane(), _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane, machine=machine))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            await filing.tick()
            await switch(h, tags.STATUS_ENFORCEMENT, "on")
            opened = await client.rpc(SPAWN, request_id="closed-review", **choice())
            tid, original = opened["thread_id"], opened["chat"]
            sid = original["stream_id"]
            h.gen[sid] = original["generation"]
            install_transcript(h, monkeypatch)

            async def exchange(key, message, reply):
                sent = await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key, text=message)
                assert sent["submission_confirmed"]
                await native_event(h, sid, reply, "assistant", key + "-response")
                await filing.tick()

            await exchange("first", "Use large labels on the map.", "I reviewed the label sizes.")
            source = dict(subject_kind="direct_message", subject_stream=sid, subject_id="first")
            saved = await rpc(h, "thread.update", seat(h, sid), thread_id=tid, key="origin", changes=[
                dict(kind="objective", text="Prepare the map.", source=source),
                dict(kind="decision", choice="Use large labels.", source=source),
                dict(kind="progress", result="Label size selected.", next="Export a proof.", owner="Map editor"),
            ])
            assert saved["changed"] == 3
            known, = (await rpc(h, "thread.status", seat(h, sid), thread_id=tid))["open_points"]
            assert known["kind"] == "decision"
            assert {key: known["source"][key] for key in source} == source
            if unclassified:
                await exchange("second", "Can the map include a scale bar?", "I will check the layout.")

            await die(h, pane, original)
            native = (await h.store.fetch_session(*sid.split(":")))["claude_session_id"]
            ledger, filing = await restart(h, ledger)
            h.composite.thread_ledger = ledger
            h.server.handlers.update(ledger.wire_handlers())
            await resume(client, machine, sid, native)
            h.gen[sid] = (await h.store.fetch_session(*sid.split(":")))["session_generation"]
            assert h.gen[sid] != original["generation"]
            for _ in range(3):
                await filing.tick()

            desk, lead = seat(h, SEAT_A), seat(h, SEAT_B)
            ledger.questions_path = str(tmp_path / "review-questions.db")
            with closing(NotificationStore(ledger.questions_path)):
                await switch(h, tags.CLOSE_CHECK, "on")
                await switch(h, tags.CLOSE_NOTICE, "on")
                plan = await command(h, "due", caller=desk, preview=True)
                assert tid in plan["open_ids"]
                await enable_rolling(h, plan)

                if unclassified:
                    before = await rpc(h, "thread.due", desk)
                    open_item, = [item for item in before["threads"] if item["thread_id"] == tid]
                    assert open_item["obligations"]["messages"] == 1
                    assert open_item["obligations"]["unfiled"] == 1
                    assert not any(item["thread_id"] == tid for item in before["unknown"])
                    checkpoint = None
                else:
                    checkpoint = tags.timestamp(datetime.now(timezone.utc) + timedelta(days=1))
                    await reviewed(h, desk, identity=tid, next_check=checkpoint)

                await h.store.mark_closed(*sid.split(":"), closed_at=iso_now(), pane_status="pane_dead",
                                          expected_generation=h.gen[sid], close_kind="manager_close",
                                          death_evidence="terminated")
                await h.store.update_session(*SEAT_B.split(":"), visibility="hidden")
                await h.sessions.refresh()
                assert (await h.store.fetch_session(*sid.split(":")))["status"] == "closed"
                assert (await h.store.fetch_session(*SEAT_B.split(":")))["visibility"] == "hidden"
                await command(h, "lead.set", tid, caller=desk, stream=SEAT_B)
                shown = await rpc(h, "thread.show", lead, thread_id=tid)
                assert shown["state"] == "open" and shown["canonical_thread_id"] == tid
                assert shown["merged_into"] is None
                assert shown["lead_qualifies"] and shown["lead"] == dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
                assert (await rpc(h, "thread.status", lead, thread_id=tid))["open_points"] == [known]

                def origin(conn):
                    chat, = conn.execute("SELECT stream_id,generation FROM v2_thread_chats WHERE thread_id=?", (tid,))
                    return (tuple(chat), thread_chat.closed_source(conn, tid), thread_direct.audience(conn, tid),
                            conn.execute("""SELECT count(*) FROM v2_thread_filing_state
                                WHERE source='plus_change' AND subject_id=?""", (tid,)).fetchone()[0])

                assert await h.store.read_feature(origin) == ((sid, h.gen[sid]), True, None, 0)
                await verify(h, ledger, tid, desk, lead, open_item["obligations"] if unclassified else checkpoint)

    _run(tmp_path, journey, front_desk=True)


def test_closed_origin_due_lists_exact_obligations(tmp_path, monkeypatch):
    async def verify(h, _ledger, tid, desk, lead, obligations):
        def review_state(conn):
            return tuple(events.job(conn, tid)), notices(conn, tid)

        before = await h.store.read_feature(review_state)
        with pytest.raises(VerbError) as denied:
            await rpc(h, "thread.due", lead)
        assert denied.value.code == "thread_ledger_unauthorized"

        due = await rpc(h, "thread.due", desk)
        assert await h.store.read_feature(review_state) == before
        unknown = [item for item in due["unknown"] if item["thread_id"] == tid]
        assert not unknown, f"Verified closed Chat classified as unknown: {unknown}"
        item, = [item for item in due["threads"] if item["thread_id"] == tid]
        assert item["obligations"] == obligations
        assert not any(entry["thread_id"] == tid for entry in due["missed"])

    run_closed_origin(tmp_path, monkeypatch, verify, unclassified=True)


def notices(conn, tid):
    return [dict(row) for row in conn.execute("""SELECT notice_id,kind,recipient_stream_id,metadata,body
        FROM v2_outbound_notices
        WHERE kind IN (?, 'thread_status_reminder') AND json_extract(metadata,'$.thread_id')=?
        ORDER BY rowid""", (events.NOTICE, tid))]


def test_closed_origin_worker_recovers_on_eligible_retry(tmp_path, monkeypatch):
    async def verify(h, ledger, tid, desk, lead, checkpoint):
        # A real desk checkpoint wakes the real worker after the quiet window.
        due = tags.instant(checkpoint)
        key = events.notice_key(tid, "deadline", checkpoint)

        def state(conn):
            job = events.job(conn, tid)
            claim = conn.execute("SELECT count(*) FROM v2_thread_review_notice_claims WHERE notice_id=?",
                                 (key,)).fetchone()[0]
            return (job["dirty"], job["failures"], job["retry_at"], job["deadline"], claim, notices(conn, tid))

        def activity(conn):
            assert events.binding(conn, ledger) == (SEAT_A, h.gen[SEAT_A])
            assert events.holder(conn, tid) == (SEAT_B, h.gen[SEAT_B])
            history, _ = events.status._history(conn, tid)
            assert thread_remaining.gaps(conn, ledger, tid, SEAT_B, history) == {}
            latest = next(thread_remaining._activity_rows(conn, ledger, tid, SEAT_B), None)
            return tags.instant(latest["happened_at"]) if latest is not None else None

        last = await h.store.read_feature(activity)
        assert last is not None and last + events.review.QUIET <= due
        assert await h.store.read_feature(state) == (1, 0, None, checkpoint, 0, [])

        original_snooze = thread_remaining._snooze

        def unavailable_once(conn, active_ledger, identity, now):
            if identity != tid:
                return original_snooze(conn, active_ledger, identity, now)
            # Evaluation has staged the notice in the savepoint before the question read fails.
            staged, = notices(conn, tid)
            assert staged["notice_id"] == key
            raise sqlite3.OperationalError("fixture question source temporarily unavailable")

        with monkeypatch.context() as fault:
            fault.setattr(thread_remaining, "_snooze", unavailable_once)
            await events.drain(ledger, due)

        retry = due + timedelta(seconds=30)
        failed = (1, 1, tags.timestamp(retry), checkpoint, 0, [])
        assert await h.store.read_feature(state) == failed
        await events.drain(ledger, retry - timedelta(seconds=1))
        assert await h.store.read_feature(state) == failed

        await events.drain(ledger, retry)
        *settled, queued = await h.store.read_feature(state)
        assert settled == [0, 0, None, None, 1], "Eligible retry must settle the closed-origin job and commit one claim"
        notice, = queued
        assert (notice["notice_id"], notice["kind"], notice["recipient_stream_id"]) == (key, events.NOTICE, SEAT_A)
        assert json.loads(notice["metadata"]) == dict(
            root_generation=h.gen[SEAT_A], thread_id=tid, review="deadline", cause=checkpoint)
        assert "Checkpoint due. Read thread due and recheck custody." in notice["body"]
        await events.drain(ledger, retry + timedelta(days=1))
        assert await h.store.read_feature(state) == (*settled, queued)

    run_closed_origin(tmp_path, monkeypatch, verify)
