"""A voice send Claude queued behind a working turn lands late (provider_queued).

The client's voice row learns `landed` only from receipt evidence: its queued
echo was stamped while the receipt was still pending. The late promotion must
push the existing durable receipt frame, scoped like the stream's chat events.
"""

from __future__ import annotations

import asyncio

import comms as comms_module
from main import assemble_server, assemble_sessions
from queue_map import QueueMap
from store import Store
from test_send_semantics import HOST, NAME, _new_comms
from test_send_transcript_proof import STREAM, SilentTmux, _send, wire

VOICE_META = {"voice": {"duration_s": 11.744}}


def test_a_late_queued_voice_landing_pushes_its_durable_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(comms_module, "TRANSCRIPT_PROOF_BOUND_S", 0.05)

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.queue_map = QueueMap(on_unclaimed=comms.promote_queued_send)
        pushed = []

        async def broadcast(frame):
            pushed.append(frame)

        comms.broadcast = broadcast
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(_send(comms, "voice-send-late", "queued words",
                                            optimistic_id="voice-opt-1", meta=VOICE_META))
            assert result["delivery"] == "committed_pending_proof"
            assert pushed == []
            comms.queue_map.add(STREAM, wire("voice-send-late", "queued words"))
            await asyncio.gather(*comms._background_promotions)
            receipt = await store.get_send_receipt(STREAM, "voice-send-late")
            assert (receipt["state"], receipt["delivery"], receipt["reason"]) == ("landed", "landed", "provider_queued")
            assert receipt["meta"] == VOICE_META
            # Only the inner receipt names the request, so the push cannot settle
            # the send's own pending RPC on a client that keys replies by request_id.
            assert pushed == [{"type": "send.receipt.get.ok", "stream_id": STREAM,
                               "found": True, "receipts": [receipt]}]
            assert receipt["request_id"] == "voice-send-late"
            # A repeat sighting promotes nothing, so nothing more is pushed.
            comms.queue_map.add(STREAM, wire("voice-send-late", "queued words"))
            await asyncio.gather(*comms._background_promotions)
            assert len(pushed) == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_a_late_no_header_enqueue_pushes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(comms_module, "TRANSCRIPT_PROOF_BOUND_S", 0.05)

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.queue_map = QueueMap(on_unclaimed=comms.promote_queued_send)
        pushed = []

        async def broadcast(frame):
            pushed.append(frame)

        comms.broadcast = broadcast
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            await comms.send(_send(comms, "voice-send-bare", "queued words", meta=VOICE_META))
            comms.queue_map.add(STREAM, tmux.pastes[0])
            await asyncio.gather(*comms._background_promotions)
            assert pushed == []
        finally:
            store.stop()
    asyncio.run(go())


def test_a_pushed_receipt_reaches_only_clients_that_see_its_stream():
    class Peer:
        remote_address = ("127.0.0.1", 12345)

    async def go():
        store = Store(":memory:")
        store.start()
        try:
            sessions = assemble_sessions(store, local_host=HOST)
            await sessions.open(HOST, "shown", provider="claude", visibility="default", pane_status="pane_alive")
            await sessions.open(HOST, "nested", provider="claude", visibility="hidden", pane_status="pane_alive")
            server = assemble_server(store=store, sessions=sessions, local_host=HOST)
            peer = Peer()
            server._client_include_subagents[peer] = False
            for name, seen in (("shown", True), ("nested", False)):
                frame = {"type": "send.receipt.get.ok", "request_id": "r", "stream_id": f"{HOST}:{name}",
                         "found": True, "receipts": [{"to_stream_id": f"{HOST}:{name}", "request_id": "r"}]}
                assert (server._frame_for_client(peer, frame["type"], frame) == frame) is seen, name
        finally:
            store.stop()
    asyncio.run(go())
