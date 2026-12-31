"""A classified message leaves for its thread at once, and the lead's answer returns as soon as it is filed."""
import asyncio

import pytest

import home_handover as handover
from assistant_lane_rulings import IDLE_CHECK_SECONDS, AssistantLaneRulings
from test_home_handover import WORDS, pump
from test_home_result import linked
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import SEAT_B, classify, journey_of, pending, query, rpc, say
from thread_filing import ThreadLedgerFiling

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def soon(check):
    """Far less than the regular check, which is only the safety net."""
    assert IDLE_CHECK_SECONDS == 15
    async with asyncio.timeout(IDLE_CHECK_SECONDS / 3):
        while not await check():
            await asyncio.sleep(.02)


def journey(tmp_path, monkeypatch, body):
    async def run(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        install_transcript(h, monkeypatch)
        h.server.lane_rulings = rulings = AssistantLaneRulings(h.server)

        async def quiet(**_):
            return False
        monkeypatch.setattr(rulings.advisor_sessions, "tick", quiet)
        ticks, tick = [], rulings.tick

        async def counted(**options):
            ticks.append(options)
            return await tick(**options)
        monkeypatch.setattr(rulings, "tick", counted)
        await rulings.start()

        async def idle():
            """The loop has done its first passes and now sleeps until the regular check."""
            async def still():
                count = len(ticks)
                await asyncio.sleep(1.2)
                return len(ticks) == count
            async with asyncio.timeout(10):
                while not await still():
                    pass
        try:
            await body(h, client, idle)
        finally:
            await rulings.stop()
    journey_of(tmp_path, monkeypatch, run)


def test_a_classified_message_goes_out_at_once(tmp_path, monkeypatch):
    async def body(h, client, idle):
        row, own = await say(h, client, "whole", text=WORDS)
        await idle()
        assert h.inputs_at(SEAT_B) == 0
        await classify(h, row, own, dict(places=[h.thread]))

        async def arrived():
            return h.inputs_at(SEAT_B) == 1
        await soon(arrived)
    journey(tmp_path, monkeypatch, body)


async def landed(h, client):
    """The lead has the message and its answer is stored, but not filed yet."""
    row, own = await say(h, client, "whole", text=WORDS)
    await classify(h, row, own, dict(places=[h.thread]))

    async def delivered():
        await pump(h)
        return (await pending(h, row))["home_parts"][0]["state"] == "landed"
    await soon(delivered)
    assert h.inputs_at(SEAT_B) == 1
    await native_event(h, SEAT_B, "Blue is back.", "assistant", "final")
    assert not await linked(client, "whole")


def test_a_filed_answer_comes_back_at_once(tmp_path, monkeypatch):
    async def body(h, client, idle):
        await landed(h, client)
        await idle()
        assert not await linked(client, "whole")
        await ThreadLedgerFiling(h.ledger).tick()

        async def published():
            return await linked(client, "whole") == ["Blue is back."]
        await soon(published)
        # Nothing is left to do, so the next filing pass wakes nobody.
        await idle()
        h.server.lane_rulings._wake.clear()
        await ThreadLedgerFiling(h.ledger).tick()
        assert not h.server.lane_rulings._wake.is_set()
    journey(tmp_path, monkeypatch, body)


def test_the_wake_and_the_regular_check_publish_one_answer(tmp_path, monkeypatch):
    async def body(h, client, idle):
        await landed(h, client)
        filing = ThreadLedgerFiling(h.ledger)
        await asyncio.gather(filing.tick(), *(handover.drain(h.ledger) for _ in range(3)))
        for _ in range(2):
            h.server.lane_rulings._wake.set()
            await asyncio.gather(filing.tick(), h.server.lane_rulings.tick(periodic=True), handover.drain(h.ledger))
        await idle()
        assert await linked(client, "whole") == ["Blue is back."] and h.inputs_at(SEAT_B) == 1
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='whole'")) == 1
    journey(tmp_path, monkeypatch, body)
