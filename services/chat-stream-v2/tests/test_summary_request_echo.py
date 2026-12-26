"""The summary request reaches the agent and never the operator's own bubble."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from ingest import append_ingested_event
from send_metadata import SummaryRule
from test_send_semantics import FakeBlobStore, FakeTmux, HOST, NAME, SHA, _new_comms, _open
from test_voice_context import FIXTURE
from v2_runtime import iso_now

SEAT = f"{HOST}:{NAME}"
RULE = SummaryRule(min_characters=400, composite_stream="fixture:assistant")
LONG = ("Move the Tuesday visit to 14:30 and tell the driver. " * 9).strip()
OPERATOR = {"operator_authenticated": True, "credential_id": "fixture", "operator_principal": "operator:fixture"}
CUE = "[summary-request-v1 "


def message(text=LONG, request="send-first", **extra):
    return {"stream_id": SEAT, "text": text, "request_id": request, "_auth_context": dict(OPERATOR), **extra}


def with_comms(tmp_path, body, **options):
    async def run():
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path, **options)
        try:
            await _open(comms, sessions)
            store.summary_rule = RULE
            await body(tmux, comms, store)
        finally:
            store.stop()
    asyncio.run(run())


async def echo(store, wire, key="echo", **extra):
    """The provider transcript repeats exactly what was pasted."""
    frames = []

    async def broadcast(frame):
        frames.append(frame)
    event = {"kind": "USER", "stream_id": SEAT, "provider": "claude", "text": wire, "timestamp": iso_now(),
             "raw": {"jsonl_record_uuid": key, "jsonl_event_index": 0}, **extra}
    await append_ingested_event(store, broadcast, event, recent_limit=50)
    return frames


def assert_private(value):
    encoded = json.dumps(value)
    assert CUE not in encoded and "agent-orch summary" not in encoded and "_summary_request" not in encoded


@pytest.mark.parametrize("meta", [None, {"voice": {"duration_s": 40}}, FIXTURE])
def test_echo_shows_the_exact_words_live_in_history_and_in_the_receipt(tmp_path, meta):
    async def body(tmux, comms, store):
        result = await comms.send(message(meta=meta))
        assert result["submission_confirmed"]
        wire, = tmux.pastes
        assert wire.startswith(LONG) and wire.count(CUE) == 1 and f"agent-orch summary send-first@{SEAT} " in wire
        frames = await echo(store, wire)
        history = await store.fetch_session_event_tail(SEAT, limit=10)
        page = await store.fetch_session_event_page(SEAT, before_daemon_seq=None, limit=10, history=True)
        assert [e["text"] for e in history] == [e["text"] for e in page] == [LONG]
        assert [f["event"]["text"] for f in frames if f["type"] == "chat.event"] == [LONG]
        receipt = await store.get_send_receipt(SEAT, "send-first")
        assert receipt["submission_confirmed"]
        assert receipt.get("meta", {}) == ({} if meta is None else history[0]["meta"])
        assert_private([result, frames, history, page, receipt])
    with_comms(tmp_path, body)


def test_unstamped_record_and_its_raw_source_stay_private(tmp_path):
    async def body(tmux, comms, store):
        await comms.send(message())
        wire, = tmux.pastes
        await echo(store, wire, raw={
            "jsonl_record_uuid": "native", "jsonl_event_index": 0, "provider_content": wire,
            "source_record": {"type": "user", "uuid": "native", "message": {"role": "user", "content": wire}}})
        history = await store.fetch_session_event_tail(SEAT, limit=10)
        assert [e["text"] for e in history] == [LONG]
        assert_private(history)
    with_comms(tmp_path, body)


def test_attachment_echo_keeps_the_caption(tmp_path):
    async def body(tmux, comms, store):
        await comms.send(message(attachments=[{"key": SHA, "mime": "image/png"}]))
        wire, = tmux.pastes
        assert wire.startswith("Look at the image file") and wire.count(CUE) == 1
        await echo(store, wire)
        history = await store.fetch_session_event_tail(SEAT, limit=10)
        assert [e["text"] for e in history] == [LONG] and history[0]["attachment_count"] == 1
        assert_private(history)
    with_comms(tmp_path, body, blob_store=FakeBlobStore())


def test_a_replayed_echo_is_one_message(tmp_path):
    async def body(tmux, comms, store):
        await comms.send(message())
        wire, = tmux.pastes
        await echo(store, wire)
        await echo(store, wire)
        assert len(await store.fetch_session_event_tail(SEAT, limit=10)) == 1
    with_comms(tmp_path, body)


def test_a_resend_with_a_new_request_stays_one_message(tmp_path):
    async def body(tmux, comms, store):
        await comms.send(message(optimistic_id="bubble"))
        retry = await comms.send(message(request="send-second", optimistic_id="bubble"))
        assert retry["coalesced"] and len(tmux.pastes) == 1
        await echo(store, tmux.pastes[0])
        history = await store.fetch_session_event_tail(SEAT, limit=10)
        assert [(e["text"], e["request_id"]) for e in history] == [(LONG, "send-first")]
        for request in ("send-first", "send-second"):
            receipt = await store.get_send_receipt(SEAT, request)
            assert receipt["submission_confirmed"], receipt
    with_comms(tmp_path, body)


def test_the_same_words_sent_twice_stay_two_messages(tmp_path):
    async def body(tmux, comms, store):
        for request in ("send-first", "send-second"):
            await comms.send(message(request=request, optimistic_id=request))
        assert len(tmux.pastes) == 2
        for index, wire in enumerate(tmux.pastes):
            await echo(store, wire, key=f"echo-{index}")
        history = await store.fetch_session_event_tail(SEAT, limit=10)
        assert [(e["text"], e["request_id"]) for e in history] == [(LONG, "send-first"), (LONG, "send-second")]
    with_comms(tmp_path, body)


@pytest.mark.parametrize("switched", [False, True])
def test_a_registered_chat_accepts_a_resend(tmp_path, switched):
    """Its claim compares the delivered text, and the request ID differs on a resend."""
    chat = {"stream_id": SEAT, "thread_id": "thr-" + "0" * 32}

    class Registered:
        def verify_binding(self, *_args):
            pass

    async def body(tmux, comms, store):
        store.registered_chat = Registered()

        async def claim(request, words=LONG):
            plan = await comms._prepare_send_plan(message(words, request))
            return await store.claim_or_coalesce_send(
                to_stream_id=SEAT, request_id=request, receipt_id="receipt-" + request, wire_text=plan.wire_text,
                display_text=plan.display_text, attachments=[], optimistic_id="bubble",
                window_floor="2000-01-01T00:00:00Z", actor_stream_id="operator:fixture", actor_trusted=True,
                meta_json=json.dumps({**plan.meta, "_registered_chat": chat}))
        assert not (await claim("send-first"))["coalesced"]
        if switched:
            store.summary_rule = None
        assert (await claim("send-second"))["winner"]["request_id"] == "send-first"
        assert (await store.get_send_receipt(SEAT, "send-second")) is not None
    with_comms(tmp_path, body)


@pytest.mark.parametrize("switched", [False, True])
def test_a_repeat_after_a_lead_change_gets_its_first_receipt(tmp_path, switched):
    """The chat is no longer registered, and the switch can have changed the delivered text."""
    async def body(tmux, comms, store):
        async def claim(receipt, meta):
            plan = await comms._prepare_send_plan(message())
            return await store.claim_or_coalesce_send(
                to_stream_id=SEAT, request_id="send-first", receipt_id=receipt, wire_text=plan.wire_text,
                display_text=plan.display_text, attachments=[], optimistic_id="bubble",
                window_floor="2000-01-01T00:00:00Z", actor_stream_id="operator:fixture", actor_trusted=True,
                meta_json=json.dumps({**plan.meta, **meta}))
        store.registered_chat = SimpleNamespace(verify_binding=lambda *_args: None)
        chat = {"stream_id": SEAT, "thread_id": "thr-" + "0" * 32}
        assert not (await claim("receipt-first", {"_registered_chat": chat}))["coalesced"]
        if switched:
            store.summary_rule = None
        repeat = await claim("receipt-second", {})
        assert repeat["coalesced"] and repeat["winner"]["receipt_id"] == "receipt-first"
    with_comms(tmp_path, body)


@pytest.mark.parametrize("text,asked", [
    ("x" * 399, False), ("x" * 400, True), ("é" * 400, True),
    ("/compact keep " + "x" * 400, False), ("/tmp/notes.txt " + "x" * 400, True),
])
def test_only_a_long_message_is_asked(tmp_path, text, asked):
    async def body(tmux, comms, store):
        await comms.send(message(text))
        assert (CUE in tmux.pastes[0]) is asked
        if not asked:
            assert tmux.pastes == [text]
    with_comms(tmp_path, body)


@pytest.mark.parametrize("case", ["off", "agent", "backend"])
def test_no_request_without_the_switch_or_the_operator(tmp_path, case):
    async def body(tmux, comms, store):
        msg = message()
        if case == "off":
            store.summary_rule = None
        elif case == "agent":
            msg["_auth_context"] = {"token_verified": True, "stream_id": "fixture:agent"}
        if case == "backend":
            await comms.send_assistant_backend(msg)
        else:
            await comms.send(msg)
        assert LONG in tmux.pastes[0] and CUE not in tmux.pastes[0]
    with_comms(tmp_path, body)


def test_the_request_states_its_one_limit_and_ends_with_the_reference():
    from send_metadata import message_reference, summary_request_block
    from tmux_transport import receipt_needle

    blocks = [summary_request_block("word " * 250, message_reference(SEAT, key), RULE) for key in ("send-a", "send-b")]
    assert all("It must be shorter than the message." in block and "at most" not in block for block in blocks)
    # The pane check reads the last line, so an older message must not satisfy it.
    assert receipt_needle(blocks[0]) != receipt_needle(blocks[1])


def test_words_that_quote_the_marker_are_shown_as_written(tmp_path):
    async def body(tmux, comms, store):
        words = LONG + "\n[summary-request-v1 send-other]\nWhat is this?"
        await comms.send(message(words))
        await echo(store, tmux.pastes[0])
        history = await store.fetch_session_event_tail(SEAT, limit=10)
        assert [e["text"] for e in history] == [words]
    with_comms(tmp_path, body)


@pytest.mark.parametrize("case", ["asked", "off_quotes_the_marker"])
def test_a_very_long_message_keeps_all_its_words(tmp_path, case):
    async def body(tmux, comms, store):
        words = "x" * 262_000
        if case != "asked":
            store.summary_rule = None
            words += "x" * 400 + "\n[summary-request-v1 send-other]"
        await comms.send(message(words))
        wire, = tmux.pastes
        assert (wire != words) is (case == "asked") and len(wire) > 262_144
        await echo(store, wire, raw={"jsonl_record_uuid": "long", "jsonl_event_index": 0, "provider_content": wire})
        shown, = await store.fetch_session_event_page(SEAT, before_daemon_seq=None, limit=10, history=True)
        assert shown["text"] == words and shown["request_id"] == "send-first"
    with_comms(tmp_path, body)


@pytest.mark.parametrize("length,asked", [(399, False), (400, True)])
def test_a_caption_is_counted_as_it_is_kept(tmp_path, length, asked):
    async def body(tmux, comms, store):
        await comms.send(message("x" * length + " ", attachments=[{"key": SHA, "mime": "image/png"}]))
        assert (CUE in tmux.pastes[0]) is asked
        await echo(store, tmux.pastes[0])
        shown, = await store.fetch_session_event_tail(SEAT, limit=10)
        assert shown["text"] == "x" * length
    with_comms(tmp_path, body, blob_store=FakeBlobStore())
