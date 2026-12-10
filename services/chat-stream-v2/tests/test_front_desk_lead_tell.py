"""A qualifying bound lead's plain tell to the desk wakes it; other plain tells stay held.

Drives the real tell verb, the composite alias and the front-desk digest. The
portable fixture replaces only pane I/O.
"""
import time
from types import SimpleNamespace

import pytest

from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_peer_ingress import LANE, _bind_lane_lead, setup_filing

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
        lead = await h.tell(tell_id="lead-note", text="A lead's plain note")
        assert lead["delivery_status"] == "delivered" and h.inputs_at(SEAT_A) == 2
        await _bind_lane_lead(h, SEAT_B)  # The lane moves to another lead.
        moved = await h.tell(tell_id="former-lead", text="A former lead's plain note")
        assert moved["delivery_status"] == "persisted" and h.inputs_at(SEAT_A) == 2
        assert len(await h.holds()) == 2

    _run(tmp_path, body, front_desk=True, digest=True)


def test_only_the_daemon_lookup_marks_a_lead_tell(tmp_path, monkeypatch):
    import thread_delivery_resolver

    async def body(h):
        await setup_filing(h)
        forged = await h.tell(tell_id="forged", text="Plain note", _front_desk_lead_tell="wl-forged")
        assert forged["delivery_status"] == "persisted" and h.inputs_at(SEAT_A) == 0
        await _bind_lane_lead(h, SENDER)

        def broken(conn, stream, generation):
            raise RuntimeError("lookup unavailable")
        monkeypatch.setattr(thread_delivery_resolver, "led_lane", broken)
        failed = await h.tell(tell_id="lookup-failed", text="Plain note from the lead")
        assert failed["delivery_status"] == "persisted" and h.inputs_at(SEAT_A) == 0

    _run(tmp_path, body, front_desk=True, digest=True)


@pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "keyless"])
def test_a_held_batch_rides_the_leads_wake_tell(tmp_path, monkeypatch, keyed):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(h):
        await setup_filing(h)
        await h.tell(tell_id="held-note", text="Routine held note")
        digest = h.composite.front_desk_digest
        await digest.tick()
        assert digest.offers
        await _bind_lane_lead(h, SENDER)
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)
        h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda row: row["session_generation"])
        record = h.tmux.paste

        async def paste(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            await record(name, text)

        monkeypatch.setattr(h.tmux, "paste", paste)
        reply = await h.tell(text="The operator's answer", **({"tell_id": "lead-answer"} if keyed else {}))
        assert reply["action_committed"] and reply["delivery_status"] != "persisted", reply
        [(_, wire)] = [(name, text) for name, text in h.tmux.inputs if name == SEAT_A.split(":", 1)[1]]
        assert "The operator's answer" in wire and "Routine held note" in wire

    _run(tmp_path, body, front_desk=True, digest=True)


def test_a_closed_lanes_lead_and_borrowed_or_typed_tells_stay_held(tmp_path, monkeypatch):
    import thread_delivery_resolver

    async def body(h):
        await setup_filing(h)
        await _bind_lane_lead(h, SENDER)
        digest = h.composite.front_desk_digest
        lookups = []
        led_lane = thread_delivery_resolver.led_lane
        monkeypatch.setattr(thread_delivery_resolver, "led_lane",
                            lambda *args: lookups.append(args) or led_lane(*args))
        typed = await digest.ingress(target_stream_id=SEAT_A, body="Plain words", verb="tell", msg={
            "tell_id": "typed", "from_stream_id": SENDER, "_auth_context": h.peer(),
            "_outbound_notice_kind": "work_item_tracking"})
        borrowed = await digest.ingress(target_stream_id=SEAT_A, body="Plain words", verb="tell", msg={
            "tell_id": "borrowed", "from_stream_id": SEAT_B, "_auth_context": h.peer()})
        assert typed["front_desk_disposition"] == borrowed["front_desk_disposition"] == "hold"
        assert lookups == []  # Neither has a sender key, so neither reads the store.

        def close(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET work_state='done' WHERE lane_id=?", (LANE,))
        await h.store.submit(close)
        closed = await h.tell(tell_id="closed-lane", text="A closed lane's plain note")
        assert closed["delivery_status"] == "persisted" and h.inputs_at(SEAT_A) == 0

    _run(tmp_path, body, front_desk=True, digest=True)


def test_an_expired_lead_entry_no_longer_wakes(tmp_path):
    async def body(h):
        await setup_filing(h)
        await _bind_lane_lead(h, SENDER)
        digest = h.composite.front_desk_digest
        msg = {"from_stream_id": SENDER, "_auth_context": h.peer()}
        await digest._note_lead_tell(SEAT_A, msg)
        assert digest._lead_tell(SEAT_A, msg)
        key = (SEAT_A, SENDER, h.gen[SENDER])
        digest.lead_tells[key] = (digest.lead_tells[key][0], time.monotonic() - 1)
        assert not digest._lead_tell(SEAT_A, msg)

    _run(tmp_path, body, front_desk=True, digest=True)
