"""Rehearse both rollback boundaries on a disposable chat, notification and asset store."""
import asyncio
import json
from time import perf_counter

import pytest

import test_send_semantics
import thread_composite
import thread_leads
import thread_home
import thread_record
import thread_tags
from sessions import VerbError
from store import Store
from store_routing import _open_direct_dispatches_conn
from store_work_lanes import require_accountable_lane_census
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, SENDER, _run
from test_advisor_rule_forward import input_row, operator
from test_assistant_home_protection import seat as assistant_seat
from test_thread_answer import ANSWER, answer, bind, save, seat, status
from test_thread_assets import ask, enable as assets_enabled, get, publish, services, status as question
from test_thread_cutover import cutoff
from test_thread_direct import OPERATOR, prepare
from test_thread_lane_continuity import mapped
from test_thread_overlap import restart
from test_thread_record import enable, rpc
from test_thread_start import clients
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


@pytest.mark.parametrize("mobile_first", [False, True])
def test_protected_home_rollback_reopens_original_after_lost_ack(tmp_path, monkeypatch, mobile_first):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "rollback-home.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            with_hold = devices[int(mobile_first)][1]
            after_reopen = devices[int(not mobile_first)][1]
            async with operator(h, with_hold) as web:
                async def switch(value, *, revision=None):
                    return await web.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME,
                                         value=value, **({"home_revision": revision} if revision else {}))

                assert (await switch("on"))["value"] == "on"
                assert (await switch("off"))["value"] == "off"
                assert (await switch("on"))["value"] == "on"
                await web.rpc("thread_ledger.setting.set", name=thread_tags.SHARED_HOME_HISTORY, value="on")

            accepted = asyncio.Event()
            release_ack = asyncio.Event()
            original_broadcast = h.composite.broadcast

            async def hold_ack(frame):
                if frame.get("event", {}).get("message_id") == "accepted-home-input":
                    accepted.set()
                    await release_ack.wait()
                if original_broadcast:
                    await original_broadcast(frame)

            h.composite.broadcast = hold_ack
            frame = dict(stream_id=COMPOSITE_CHAT, msg_id="accepted-home-input", thread_home_v2=True,
                         protected_home_v1=True, message="Example saved request")
            try:
                async with operator(h, with_hold) as lost:
                    await lost.send(dict(type="send", request_id="lost-request", **frame))
                    await asyncio.wait_for(accepted.wait(), timeout=5)
                    original = await input_row(h, frame["msg_id"])
                    saved_home = json.loads(original["route_json"])["home_thread_id"]
                    receipt = await h.store.submit(lambda conn: thread_home.original_receipt(conn, COMPOSITE_CHAT, frame["msg_id"]))
                    assert receipt and original["routing_state"] == "queued"
                    lost.ws.transport.abort()
                    release_ack.set()
            finally:
                release_ack.set()
                h.composite.broadcast = original_broadcast

            async with operator(h, after_reopen) as writer:
                unrelated = await writer.rpc("thread_ledger.thread.open", title="Independent operation",
                                             request_id="created-after-lost-ack")
                unrelated_id = unrelated["thread_id"]
                before_view = await writer.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
                await writer.rpc("thread_ledger.setting.set", name=thread_tags.SHARED_HOME_HISTORY, value="off")
                legacy_view = await writer.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
                assert [(item.get("message_id"), item.get("daemon_seq")) for item in legacy_view["events"]] == [
                    (item.get("message_id"), item.get("daemon_seq")) for item in before_view["events"]]
                assert thread_home.SHARED_HISTORY_CAPABILITY not in h.composite.project_session({})["capabilities"]
                old_request = dict(stream_id=COMPOSITE_CHAT, msg_id="legacy-client-after-view-rollback",
                                   message="Example legacy client request")
                old_client = await writer.rpc("send", **old_request)
                assert old_client.get("error_code") == "thread_writer_upgrade_required"
                assert not await input_row(h, old_request["msg_id"])
                paused = await writer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="off")
                assert paused["value"] == "paused"

            h.composite.thread_ledger, _ = await restart(h, h.ledger)
            h.server.handlers.update(h.ledger.wire_handlers())
            async with operator(h, after_reopen) as reader:
                allowed = await reader.rpc("thread_ledger.thread.show", thread_id=unrelated_id)
                assert allowed["title"] == "Independent operation"
                assert (await reader.rpc("thread_ledger.thread.show", thread_id=saved_home))["error_code"] == "thread_not_found"
                assert (await reader.rpc("send", **dict(frame, msg_id="pause-refusal")))["error_code"] == thread_home.PAUSED
                replay = await reader.rpc("send", request_id="rotated-after-reopen", **frame)
                assert replay["receipt_id"] == receipt
                assert replay["assistant_composite"]["event_id"] == original["event_id"]
                assert replay["assistant_composite"]["duplicate"]
                assert await input_row(h, frame["msg_id"]) == original
                caps = h.composite.project_session({})["capabilities"]
                assert caps[thread_home.CAPABILITY] is True and thread_home.SHARED_HISTORY_CAPABILITY not in caps

                async def deliver(route):
                    assert route["route_target"] == SEAT_A
                    return {"delivery": "landed"}

                h.composite.dispatch = deliver
                await h.composite._run_worker()
                dispatched = await input_row(h, frame["msg_id"])
                async with assistant_seat(h, SEAT_A) as desk:
                    args = dict(request_id="publish:" + dispatched["dispatch_id"], composite_stream_id=COMPOSITE_CHAT,
                                dispatch_id=dispatched["dispatch_id"], reply_to_message_id=frame["msg_id"],
                                publish_kind="prose", response_state="final", message="Example settled reply", owes="none")
                    final = await desk("assistant.publish", **args)
                    assert final.get("event_id"), final
                    assert (await desk("assistant.publish", **args))["duplicate"]
                outstanding = await h.store.submit(lambda conn: _open_direct_dispatches_conn(conn, COMPOSITE_CHAT))
                assert dispatched["dispatch_id"] not in {item["dispatch_id"] for item in outstanding}
                history = await reader.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
                replies = [item for item in history["events"] if item.get("reply_to_message_id") == frame["msg_id"]]
                assert [item["daemon_seq"] for item in replies] == [final["event_id"]]

    _run(tmp_path, journey, front_desk=True)
