"""Rehearse both rollback boundaries on a disposable chat, notification and asset store."""
from time import perf_counter

import pytest

import test_send_semantics
import thread_composite
import thread_leads
import thread_record
import thread_tags
from sessions import VerbError
from store import Store
from store_work_lanes import require_accountable_lane_census
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_B, SENDER, _run
from test_thread_answer import ANSWER, answer, bind, save, seat, status
from test_thread_assets import ask, enable as assets_enabled, get, publish, services, status as question
from test_thread_cutover import cutoff
from test_thread_direct import OPERATOR
from test_thread_lane_continuity import mapped
from test_thread_overlap import restart
from test_thread_record import enable, rpc
from test_work_lane_thread_authority import mode

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def test_rollback_before_acceptance_and_reconcile_after(tmp_path, monkeypatch, record_testsuite_property):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    def elapsed(name, start):
        record_testsuite_property(name + "_ms", round(1000 * (perf_counter() - start), 2))

    async def journey(h):
        lane_id, _ = await mapped(h)
        sequence = await bind(h, h.thread, SENDER)
        await enable(h, "off")
        await mode(h, "off")
        await assets_enabled(h, "off")
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        frame = {"stream_id": COMPOSITE_CHAT, "text": "Queued at switch", "optimistic_id": "old-turn",
                 "request_id": "old-request", "_auth_context": OPERATOR}
        home = await h.server._on_send(frame)
        original = await h.store.get_assistant_composite_route(stream_id=COMPOSITE_CHAT, input_identity="old-turn")

        async def check_hold():
            await h.composite._run_worker()
            row = await h.store.get_assistant_composite_route(stream_id=COMPOSITE_CHAT, input_identity="old-turn")
            assert row == original and row["routing_state"] == "queued"
            assert (await h.server._on_send(frame))["receipt_id"] == home["receipt_id"]
            assert not h.tmux.inputs

        async def settings():
            return await h.ledger.write(lambda c: tuple(thread_tags.setting(c, name) for name in (
                thread_tags.LEGACY_CUTOFF, thread_tags.APPEND_V2, thread_tags.ASSET_WRITES, thread_tags.LANE_OWNERSHIP)))

        async def stage():
            await cutoff(h)
            await mode(h, "on")
            await enable(h)
            await assets_enabled(h, "on")
            assert await settings() == ("on",) * 4

        async def stop():
            await assets_enabled(h, "off")
            await enable(h, "off")
            await mode(h, "off")

        baseline = await settings()
        await stage()
        await check_hold()
        start = perf_counter()
        await stop()
        await cutoff(h, "off")
        assert await settings() == baseline == ("off",) * 4
        assert await h.store.get_assistant_composite_route(
            stream_id=COMPOSITE_CHAT, input_identity="old-turn") == original
        elapsed("pre_write_return", start)

        path = str(tmp_path / "notifications.db")
        h.ledger.questions_path = path
        await stage()
        async with services(h, tmp_path) as (notify, assets):
            saved = await save(h, h.thread)
            asked = await notify.prompt(ask(h, h.thread))
            published = await assets.asset(publish(h, h.thread))
            assert asked["type"] == "prompt.ask.ok" and published["type"] == "asset.publish.ok"
            start = perf_counter()
            await stop()
            assert await settings() == ("on", "off", "off", "off")
            with pytest.raises(VerbError, match="thread_append_v2_disabled"):
                await save(h, h.thread, "new")
            await check_hold()
            elapsed("post_write_stop", start)

        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        h.ledger.questions_path = path
        async with services(h, tmp_path) as (notify, assets):
            async def reconcile(current, epoch):
                handler = {"stream_id": current, "generation": h.gen[current]}
                await check_hold()
                lane = (await h.store.get_work_lane(lane_id))["lane"]
                assert lane["accountable_thread_id"] == h.thread and lane["executor"] == handler
                q, report = await question(notify), await get(assets)
                assert q["question_id"] == "q-public" and q["state"] == "open"
                assert q["notification_id"] == asked["question"]["notification_id"]
                assert report["asset_id"] == "findings" and report["revision"] == published["asset"]["revision"] == 1
                for item in (q, report):
                    assert item["origin_thread_id"] == item["current_thread_id"] == h.thread
                    assert item["author"] == {"stream_id": SENDER, "generation": h.gen[SENDER]}
                    assert item["handler"] == handler
                result = await status(h, saved)
                assert result["state"] == "saved" and result["dispatch_id"] == saved["dispatch_id"]

                def verify(conn):
                    require_accountable_lane_census(conn)
                    row, = thread_record.pending_rows(conn, [h.thread], 0, -1)
                    key = row["input_request_id"]
                    assert key == saved["request_id"] and row["dispatch_id"] == saved["dispatch_id"]
                    assert thread_leads.current_assignment(conn, h.thread, key) == dict(handler, assignment_sequence=epoch)
                    source = thread_composite.ThreadSource(h.ledger, h.thread, key)
                    full = thread_record.lookup(conn, key)
                    assert full["event_id"] == row["event_id"]
                    assert thread_composite._admission_proven(conn, full, source)
                    receipt, = thread_tags.receipt_rows(conn, key, source.stream)
                    return row["event_id"], receipt["receipt_id"], q["notification_id"], report["revision"]
                return await h.ledger.write(verify)

            start = perf_counter()
            snapshot = await reconcile(SENDER, sequence)
            assert await reconcile(SENDER, sequence) == snapshot
            elapsed("two_readbacks", start)
            next_epoch = await bind(h, h.thread, SEAT_B)
            assert await reconcile(SEAT_B, next_epoch) == snapshot
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await rpc(h, ANSWER, seat(h, SENDER), request_id="stale", **answer(saved, sequence))
            final = await rpc(h, ANSWER, seat(h), request_id="final", **answer(saved, next_epoch))
            again = await rpc(h, ANSWER, seat(h), request_id="retry", **answer(saved, next_epoch))
            assert again["duplicate"] and again["event_id"] == final["event_id"]
            assert (await status(h, saved))["state"] == "answered"
            assert not await h.ledger.write(lambda c: list(thread_record.pending_rows(c, [h.thread], 0, -1)))
            await check_hold()
    _run(tmp_path, journey, front_desk=True)
