"""A new work commission by the active desk needs an independently checked origin."""
import pytest

from sessions import VerbError
from start_threads import StartThreads
from test_start_threads import Desk, HOST, agent, seat
from test_thread_home_route import classify, desk_answer, journey_of, opened, say
from test_work_lane_assignment import env  # noqa: F401 - fixture

DENIED = "home_work_requires_thread"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["planner", "promptless", "bare_thread", "unknown", "reason", "started", "seat", "off"])
async def test_desk_commission_origin(env, case):
    desk = await Desk.open(env)
    thread = await desk.thread()
    msg = desk.start(thread_id=thread)
    if case in {"planner", "off"}:
        msg = desk.start(spec=None, role="planner", no_thread_reason="Check a report")
    await env.store.put("thread.home.route.mode", "off" if case == "off" else "on")
    if case == "promptless":
        msg = desk.start(spec=None, role="worker", thread_id=thread)
        msg.pop("command")
    elif case == "bare_thread":
        msg = desk.start(spec=None, role="planner", thread_id=thread)
    elif case == "unknown":
        msg["home_message_id"] = "unverified"
    elif case == "reason":
        msg = desk.start(home_message_id="unverified", no_thread_reason="Routine work")
    elif case == "seat":
        other = await seat(env.store, "lead", desk.target, assigned=desk.target)
        msg = agent(other, role="planner")
    if case in {"seat", "started", "off"}:
        assert (await desk.ctl.spawn(msg, HOST))["type"] == "spawn.ok"
    else:
        with pytest.raises(VerbError) as refusal:
            await desk.ctl.spawn(msg, HOST)
        assert refusal.value.code == DENIED
        await desk.nothing_started()


@pytest.mark.usefixtures("virtual_submission_clock")
def test_desk_commission_origin_inline_and_wrong_thread(tmp_path, monkeypatch):
    async def body(h, client):
        starts = StartThreads(h.ledger)
        from test_thread_direct import install_transcript
        from test_thread_home_route import rpc, SEAT_B
        from home_handover import drain
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "inline")
        await classify(h, row, own, {"places": []})
        await desk_answer(h, row)
        row, own = await say(h, client, "ongoing")
        await classify(h, row, own, {"places": [h.thread]})
        msg = dict(_auth_context=h.desk, objective="Investigate the issue", role="planner",
                   home_message_id="ongoing", thread_id=h.thread)
        assert (await starts.refusal(msg)).code == DENIED
        await drain(h.ledger)
        assert await starts.refusal(msg) is None
        for wrong in (dict(home_message_id="inline"), dict(home_message_id=""),
                      dict(thread_id=await opened(h, "Another topic"))):
            refusal = await starts.refusal(msg | wrong)
            assert refusal and refusal.code == DENIED
        await rpc(h, "thread.finish", thread_id=h.thread)
        assert (await starts.refusal(msg)).code == DENIED
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["direct", "held", "scheduled"])
async def test_desk_commission_origin_checked_in_claim(env, path):
    """A held or scheduled link may stop being valid before the seat is claimed."""
    import home_handover

    desk = await Desk.open(env)
    await env.store.put("thread.home.route.mode", "on")
    origin = dict(thread_id=await desk.thread(), home_message_id="original")
    checked = []

    def changed(conn, stream, key, identity):
        assert (stream, key, identity) == (desk.ledger.composite_stream, "original", origin["thread_id"])
        checked.append(conn.in_transaction)
        if conn.in_transaction:
            raise ValueError(DENIED)

    env.monkeypatch.setattr(home_handover, "require_work", changed, raising=False)
    if path == "direct":
        with pytest.raises(VerbError) as error:
            await desk.spawn(**origin)
        assert error.value.code == DENIED
    elif path == "held":
        advisor = await seat(env.store, "advisor", role="advisor")
        msg = dict(desk.start(key="held", **origin), request_id="held", type="spawn")
        pending = await desk.server._on_spawn(msg)
        assert pending["type"] == "spawn.pending_ruling"
        ruled = await desk.server._on_assistant_ruling({
            "request_id": "approve", "ruling_request_id": pending["ruling_request_id"], "ruling": "approve",
            "_auth_context": agent(advisor)["_auth_context"]})
        assert ruled["state"] == "release_blocked"
    else:
        inserted = await desk.schedules.schedule_insert(desk.once(**origin))
        schedule_id = inserted["schedule"]["schedule_id"]
        with pytest.raises(VerbError) as error:
            await desk.schedules.schedule_reschedule(desk.call(
                "schedule.reschedule", schedule_id=schedule_id, fires_at_utc=desk.once()["fires_at_utc"],
                no_thread_reason="Changed plans"))
        assert error.value.code == DENIED
        with pytest.raises(VerbError) as error:
            await desk.schedules.schedule_run(desk.call("schedule.run", schedule_id=schedule_id))
        assert error.value.extra["schedule"]["last_error_code"] == DENIED
    assert checked and checked[-1] and not all(checked)
    assert desk.tmux.created == 0
    assert not await desk.store.reservations(include_expired=True)


@pytest.mark.asyncio
async def test_invalid_origin_precedes_advisor_ruling(env):
    desk = await Desk.open(env)
    await env.store.put("thread.home.route.mode", "on")
    await seat(env.store, "advisor", role="advisor")
    msg = dict(desk.start(key="held", thread_id=await desk.thread(), home_message_id="missing"),
               request_id="held", type="spawn")
    with pytest.raises(VerbError) as error:
        await desk.server._on_spawn(msg)
    assert error.value.code == DENIED
    await desk.nothing_started()
