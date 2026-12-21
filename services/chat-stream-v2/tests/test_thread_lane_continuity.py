"""Lane ownership across real deferral, accepted requests and executor changes."""

import pytest

import test_send_semantics
from sessions import VerbError
from store import Store
from store_lifecycle_authority import front_desk_spec
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, SENDER, _run
from test_thread_answer import ANSWER, answer, bind, save, seat
from test_thread_registry import configure, enable_evolution
from thread_tags import FILING
from test_thread_overlap import restart
from test_thread_record import enable, opened, rpc
from test_thread_wake import FUTURE, decide, show
from test_thread_work_notice import notices
from test_work_lane_thread_authority import mode
from test_work_lanes import seed_pending_goal
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def mapped(h):
    h.store.lifecycle_front_desk = front_desk_spec(h.composite)
    h.composite.thread_ledger = h.ledger = h.server.thread_ledger
    await h.ledger.initialize()
    await configure(h)
    await enable_evolution(h)
    await rpc(h, "setting.set", name=FILING, value="on")
    await enable(h)
    for stream in (SEAT_B, SENDER):
        await h.store.update_session(*stream.split(":", 1), role="lead")
    h.thread = await opened(h)
    sequence = await bind(h, h.thread)
    await mode(h, "on")
    key = "stream:continuity"
    lane_id = await h.store.lane_id_for(key, COMPOSITE_CHAT)
    await seed_pending_goal(h.store, "epic_fixture_continuity", lane_id)
    reply = await h.composite.operation({
        "type": "assistant.operation", "request_id": "adopt", "composite_stream_id": COMPOSITE_CHAT,
        "operation": "work_lane.adopt", "_auth_context": seat(h, SEAT_A),
        "payload": {"adoption_key": key, "title": "Continuity", "accountable_thread_id": h.thread,
                    "visible_chat": {"stream_id": COMPOSITE_CHAT}, "work_state": "paused",
                    "goals": ["epic_fixture_continuity"]},
    }, actor_stream_id=SEAT_A)
    assert reply["lane"]["accountable_thread_id"] == h.thread
    return lane_id, sequence


def test_parked_replacement_between_wakes_keeps_the_same_lane(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "continuity.db")))

    async def journey(h):
        lane_id, first = await mapped(h)
        await decide(h, h.thread, "defer", "wait", due_at=FUTURE)
        for key, stream in (("one", SEAT_B), ("two", SENDER)):
            sequence = first if stream == SEAT_B else await bind(h, h.thread, stream)
            assert (await show(h, h.thread))["state"] == "parked"
            lane = (await h.store.get_work_lane(lane_id))["lane"]
            assert lane["accountable_thread_id"] == h.thread
            assert lane["executor"] == {"stream_id": stream, "generation": h.gen[stream]}
            await return_due(h.composite)
            saved = await save(h, h.thread, key)
            if stream == SENDER:
                with pytest.raises(VerbError, match="thread_lead_unverified"):
                    await rpc(h, ANSWER, seat(h), request_id="late", **answer(saved, first))
            result = await rpc(h, ANSWER, seat(h, stream), request_id="settle-" + key, **answer(saved, sequence))
            assert result["state"] == "answered"
            assert (await show(h, h.thread))["state"] == "parked"
            h.composite.thread_ledger, _ = await restart(h, h.ledger)
        assert not [row for row in await notices(h) if row["recipient_stream_id"] == SEAT_A]

    _run(tmp_path, journey, front_desk=True)


def test_lost_lane_qualification_revokes_both_work_and_asset_authority(tmp_path, monkeypatch):
    from test_question_contract_d3 import _ask
    from test_thread_assets import enable as enable_assets, services, status

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        lane_id, sequence = await mapped(h)
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        await enable_assets(h, "on")
        async with services(h, tmp_path) as (notify, _):
            args = dict(_ask("q-public", producer=SEAT_B), thread_id=h.thread, _auth_context=seat(h))
            assert (await notify.prompt(args))["type"] == "prompt.ask.ok"
            saved = await save(h, h.thread)
            await h.store.update_session(*SEAT_B.split(":", 1), role="worker")
            assert (await h.store.get_work_lane(lane_id))["lane"]["executor"] is None
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await rpc(h, ANSWER, seat(h), request_id="stale", **answer(saved, sequence))
            assert (await status(notify))["handler"] is None
            stale = dict(_ask("q-stale", producer=SEAT_B), thread_id=h.thread, _auth_context=seat(h))
            assert (await notify.prompt(stale))["type"] == "prompt.error"

    _run(tmp_path, journey, front_desk=True)
