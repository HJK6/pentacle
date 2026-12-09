"""A qualifying bound lead's plain tell to the desk wakes it; other plain tells stay held.

Drives the real tell verb, the composite alias and the front-desk digest. The
portable fixture replaces only pane I/O.
"""
import pytest

from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_peer_ingress import _bind_lane_lead, setup_filing

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def test_a_bound_leads_plain_tell_wakes_the_desk(tmp_path):
    async def body(h):
        await setup_filing(h)
        await _bind_lane_lead(h, SENDER)
        reply = await h.tell(tell_id="lead-answer", text="The operator's answer: ship it tonight")
        assert reply["delivery_status"] == "delivered", reply
        assert h.inputs_at(SEAT_A) == 1 and await h.holds() == []

    _run(tmp_path, body, front_desk=True, digest=True)


def test_other_plain_tells_stay_held_and_prefixes_still_wake(tmp_path):
    async def body(h):
        await setup_filing(h)
        held = await h.tell(tell_id="seat-note", text="Routine note from a seat")
        assert held["delivery_status"] == "persisted" and h.inputs_at(SEAT_A) == 0
        gate = await h.tell(tell_id="seat-gate", text="GATE: synthetic decision")
        assert gate["delivery_status"] == "delivered" and h.inputs_at(SEAT_A) == 1

        await _bind_lane_lead(h, SENDER)
        await _bind_lane_lead(h, SEAT_B)  # The lane moves to another lead.
        moved = await h.tell(tell_id="former-lead", text="A former lead's plain note")
        assert moved["delivery_status"] == "persisted" and h.inputs_at(SEAT_A) == 1
        assert len(await h.holds()) == 2

    _run(tmp_path, body, front_desk=True, digest=True)
