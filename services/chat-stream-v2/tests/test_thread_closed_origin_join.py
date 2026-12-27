"""A hidden successor can file a real decision without gaining reply authority."""

from datetime import timedelta

import pytest

import thread_points
import thread_remaining
import thread_review_events as events
import thread_status_enforcement as coverage
import thread_tags as tags
from sessions import VerbError
from test_assistant_composite_addressing import SEAT_B
from test_thread_closed_origin_filing import HOME, LANE, lane, transfer, written
from test_thread_closed_origin_review import notices, run_closed_origin
from test_thread_record import OPERATOR, rpc, show

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
PROGRESS = dict(kind="progress", result="Map labels filed.", owner="Map editor", next="Send the proof.")


async def point(h, ledger, tid, lead):
    await h.store.submit(lambda c: lane(c, ledger.composite_stream))
    current = await rpc(h, "thread.status", lead, thread_id=tid)
    known, = current["open_points"]
    assert current["current"]["progress"]["result"] != PROGRESS["result"]
    return known


def batch(number):
    return [dict(PROGRESS), dict(kind="filing", point=number, home=HOME)]


def test_stale_point_refuses_entire_progress_batch(tmp_path, monkeypatch):
    async def verify(h, ledger, tid, desk, lead, checkpoint):
        known = await point(h, ledger, tid, lead)
        stale = known["point"] + 100

        def snapshot(conn):
            history, _ = events.status._history(conn, tid)
            items, *_ = thread_points.fold_counted(conn, tid, history)
            assert known["point"] in items and stale not in items
            sequences = tuple(r[0] for r in conn.execute(
                "SELECT sequence FROM v2_thread_events WHERE thread_id=? ORDER BY sequence", (tid,)))
            return (history, written(conn, tid), transfer(conn, tid), dict(events.job(conn, tid)),
                    notices(conn, tid), sequences, thread_points.receipt(conn, tid, "stale"))

        before = await h.store.read_feature(snapshot, slow=True)
        status = await rpc(h, "thread.status", lead, thread_id=tid)
        with pytest.raises(VerbError) as denied:
            await rpc(h, "thread.update", lead, thread_id=tid, key="stale", changes=batch(stale))
        assert denied.value.code == "thread_point_unavailable"
        assert await h.store.read_feature(snapshot, slow=True) == before
        after = await rpc(h, "thread.status", lead, thread_id=tid)
        assert after["open_points"] == status["open_points"] == [known]
        assert after["current"] == status["current"]

    run_closed_origin(tmp_path, monkeypatch, verify)


def test_hidden_successor_recap_after_filing_and_quiet(tmp_path, monkeypatch):
    async def verify(h, ledger, tid, desk, lead, checkpoint):
        known = await point(h, ledger, tid, lead)
        authority = await h.store.read_feature(lambda c: transfer(c, tid))
        assert not authority[1]
        saved = await rpc(h, "thread.update", lead, thread_id=tid, key="file-map",
                          changes=batch(known["point"]))
        assert saved["changed"] == 1
        assert saved["points"] == [dict(change=1, point=known["point"], id=known["id"])]
        status = await rpc(h, "thread.status", lead, thread_id=tid)
        assert status["open_points"] == []
        assert status["current"]["progress"]["result"] == PROGRESS["result"]
        statements, _ = await h.store.read_feature(lambda c: written(c, tid))
        assert statements == [(known["point"], "lane", LANE, SEAT_B, h.gen[SEAT_B])]

        def read(conn):
            return dict(events.job(conn, tid)), notices(conn, tid), transfer(conn, tid)

        actor = OPERATOR["operator_principal"]

        def pending(conn, *, unclaimed=False):
            history, _ = events.status._history(conn, tid)
            return coverage.pending(conn, ledger, tid, actor, history, strict=True, review_history=True,
                                    unclaimed=unclaimed, limit=1)

        latest = await h.store.read_feature(
            lambda c: next(thread_remaining._activity_rows(c, ledger, tid, SEAT_B)))
        due = tags.instant(latest["happened_at"]) + events.review.QUIET
        await events.drain(ledger, due - timedelta(seconds=1))
        early, _, _ = await h.store.read_feature(read)
        assert early["quiet_due"] == tags.timestamp(due)
        assert "recap" not in (await show(h, tid))["rolling"]
        await events.drain(ledger, due)
        job, sent, registration = await h.store.read_feature(read)
        assert registration == authority
        assert not job["dirty"] and not job["retry_at"] and not job["waiting_for_idle"]
        assert job["quiet_due"] is None and job["recap_checked_at"] == tags.timestamp(due)
        row = await show(h, tid, append_protocol="composite_v2")
        assert row["state"] == "open" and not row.get("held") and not row.get("waiting_for_operator")
        assert row["append_protocol"] == "composite_v1" and not row.get("append_target")
        assert "recap" not in (await rpc(h, "thread.show", lead, thread_id=tid,
                                        include_context=True)).get("rolling", {})
        if outstanding:
            # The second real operator input is unclassified even after its reply.
            item, = await h.store.read_feature(pending, slow=True)
            source = item["source"]
            assert source["subject_id"] == "second"
            assert "recap" not in row["rolling"]

            def seed_claim(conn):
                # Model a prior reminder claim on that input, without classifying it.
                with conn:
                    conn.execute(f"""INSERT INTO {coverage.TABLE}
                        (thread_id,subject_kind,subject_stream,subject_id,reminder_claim) VALUES (?,?,?,?,?)
                        ON CONFLICT(thread_id,subject_kind,subject_stream,subject_id) DO UPDATE
                        SET reminder_claim=excluded.reminder_claim WHERE reminder_claim IS NULL""",
                                 (tid, source["subject_kind"], source["subject_stream"],
                                  source["subject_id"], "fixture-existing-claim"))

            await h.store.submit(seed_claim)
            assert await h.store.read_feature(lambda c: pending(c, unclaimed=True), slow=True) == []
            assert await h.store.read_feature(pending, slow=True) == [item]
            assert "recap" not in (await show(h, tid))["rolling"]
        else:
            assert job["deadline"] == checkpoint and not sent
            assert await h.store.read_feature(pending, slow=True) == []
            recap = row["rolling"].get("recap")
            assert recap is not None, "eligible closed Chat recap missing after quiet settlement"
            assert recap["revision"]
            assert recap == dict(summary=PROGRESS["result"], owner=PROGRESS["owner"], next=PROGRESS["next"],
                                 sources=[known["source"]], revision=recap["revision"])
            await events.drain(ledger, due)
            assert (await show(h, tid))["rolling"]["recap"] == recap
        assert await h.store.read_feature(read) == (job, sent, authority)

    # Run the suppression control first, including on the failing version.
    for outstanding in (True, False):
        root = tmp_path / ("pending" if outstanding else "settled")
        root.mkdir(mode=0o700)
        with monkeypatch.context() as patch:
            run_closed_origin(root, patch, verify, unclassified=outstanding)
