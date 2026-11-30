"""The pane input and delivery row keep their original ordering when wired."""

import asyncio
from types import SimpleNamespace

import pytest

import main
from sessions import VerbError
from submission_events import EventProof, EventWatermark
from test_peer_message_provenance import HOST, NAME, PEER, PEER_AUTH, STREAM_ID, RecordingClaude, _comms


@pytest.mark.parametrize("status, confirmed", [
    ("delivered", True),
    ("committed_pending_proof", True),
    ("pasted_unsubmitted", False),
    ("proof_unavailable", False),
])
def test_comms_records_the_baseline_under_the_pane_lock_before_the_request(status, confirmed):
    async def run():
        attach = main.attach_comms_reactions
        comms, store, sessions = _comms(RecordingClaude())
        try:
            attach(comms)
            await sessions.open(HOST, NAME, provider="claude")
            lock = comms._pane_input_lock(STREAM_ID)
            calls = []
            baseline_ids = []

            async def baseline_for_target(target):
                assert target == STREAM_ID and lock.locked()
                return "generation", "identity", "baseline"

            async def deliver(msg, tell_id, route, body, digest):
                assert route["final_target"] == STREAM_ID and lock.locked()
                if tell_id == "main-tell":
                    calls.append("request")
                    return {"delivery_status": "delivered"}
                assert body == "baseline"
                baseline_ids.append(tell_id)
                calls.append("baseline")
                return {"delivery_status": status}

            async def record(target, generation, identity, tell_id, outcome):
                assert lock.locked()
                assert (target, generation, identity, outcome) == (STREAM_ID, "generation", "identity", status)
                assert baseline_ids == [tell_id]
                calls.append("record")

            comms.guidelines = SimpleNamespace(advisor_for_target=baseline_for_target, advisor_record=record)
            comms._deliver_tell = deliver
            request = {"stream_id": STREAM_ID, "from_stream_id": PEER, "_auth_context": PEER_AUTH,
                       "message": "request", "tell_id": "main-tell"}
            if confirmed:
                assert (await comms.tell(request))["delivery_status"] == "delivered"
                assert calls == ["baseline", "record", "request"]
            else:
                with pytest.raises(VerbError) as error:
                    await comms.tell(request)
                assert error.value.code == "guidelines_delivery_unconfirmed"
                assert calls == ["baseline", "record"]
            assert not lock.locked()
        finally:
            store.stop()

    asyncio.run(run())


def test_comms_writes_exchange_in_the_same_tell_delivery_row(monkeypatch):
    async def run():
        attach = main.attach_comms_reactions
        comms, store, sessions = _comms(RecordingClaude())
        try:
            attach(comms)
            parent = f"{HOST}:parent"
            await sessions.open(HOST, "parent")
            await sessions.open(HOST, NAME, parent_stream_id=parent, provider="claude")
            binding = await store.exchange_binding(parent, STREAM_ID)
            assert binding
            writes = []
            put = store.put_tell_delivery

            async def put_delivery(tell_id, envelope):
                writes.append((tell_id, dict(envelope["delivery"])))
                return await put(tell_id, envelope)

            async def deliver(msg, route, body, **kwargs):
                assert body.endswith("\nrequest")
                return (True, 1, "claude", False, EventProof("proven", STREAM_ID, 0),
                        EventWatermark(STREAM_ID, 0, "reachable"), None)

            monkeypatch.setattr(store, "put_tell_delivery", put_delivery)
            monkeypatch.setattr(comms, "_attempt_delivery", deliver)
            request = {"stream_id": STREAM_ID, "from_stream_id": parent,
                       "_auth_context": {**PEER_AUTH, "stream_id": parent},
                       "message": "request", "tell_id": "exchange-tell"}
            first = await comms.tell(request)
            replay = await comms.tell(request)
            assert replay["duplicate"] and replay["ledger_row_id"] == first["ledger_row_id"]
            [(tell_id, delivery)] = writes
            assert tell_id == request["tell_id"]
            assert delivery["exchange"] == {**binding, "kind": "tell", "ref_id": tell_id,
                                             "text": "request", "ts": delivery["enqueued_at"]}
            saved = await store.get_tell_delivery(tell_id)
            assert saved["ledger_row_id"] == first["ledger_row_id"]
            assert saved["delivery"]["exchange"]["text"] == "request"
        finally:
            store.stop()

    asyncio.run(run())
