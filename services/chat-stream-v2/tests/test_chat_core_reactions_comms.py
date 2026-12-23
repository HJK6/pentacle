"""The pane input and delivery row keep their original ordering when wired."""

import asyncio
from copy import deepcopy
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


@pytest.mark.parametrize("prepared", [False, True], ids=["direct", "prepared"])
def test_comms_writes_exchange_in_the_same_tell_delivery_row(monkeypatch, prepared):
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
            calls = []
            writes = []
            exchange_fields = comms.hooks.tell_delivery_fields
            put = store.put_tell_delivery
            promote = store.promote_tell_delivery

            def exchange(binding, tell_id, body, enqueued_at):
                calls.append(("exchange", tell_id))
                return exchange_fields(binding, tell_id, body, enqueued_at)

            async def put_delivery(tell_id, envelope, *, thread_work_check=None):
                assert thread_work_check is None
                calls.append(("put", tell_id))
                writes.append((tell_id, deepcopy(envelope["delivery"])))
                return await put(tell_id, envelope, thread_work_check=thread_work_check)

            async def promote_delivery(tell_id, digest, **kwargs):
                envelope = kwargs.get("prepared_result")
                if envelope is not None:
                    calls.append(("finalize", tell_id))
                    writes.append((tell_id, deepcopy(envelope["delivery"])))
                return await promote(tell_id, digest, **kwargs)

            async def deliver(msg, route, body, *, before_paste, **kwargs):
                assert body.endswith("\nrequest")
                watermark = EventWatermark(STREAM_ID, 0, "reachable")
                if prepared:
                    await before_paste(watermark)
                return True, 1, "claude", EventProof("proven", STREAM_ID, 0), watermark, None

            monkeypatch.setattr(comms.hooks, "tell_delivery_fields", exchange)
            monkeypatch.setattr(store, "put_tell_delivery", put_delivery)
            monkeypatch.setattr(store, "promote_tell_delivery", promote_delivery)
            monkeypatch.setattr(comms, "_attempt_delivery", deliver)
            request = {"stream_id": STREAM_ID, "from_stream_id": parent,
                       "_auth_context": {**PEER_AUTH, "stream_id": parent},
                       "message": "request", "tell_id": "exchange-tell"}
            first = await comms.tell(request)
            tell_id = request["tell_id"]
            expected = ([("put", tell_id), ("exchange", tell_id), ("finalize", tell_id)] if prepared
                        else [("exchange", tell_id), ("put", tell_id)])
            assert calls == expected, "exchange must run once before the final row write"
            replay = await comms.tell(request)
            assert replay["duplicate"] and replay["ledger_row_id"] == first["ledger_row_id"]
            assert calls == expected, "replay must leave the exchange and write sequence unchanged"
            if prepared:
                _, preparation = writes.pop(0)
                assert "exchange" not in preparation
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
