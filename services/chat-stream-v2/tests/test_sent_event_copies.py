"""A sent chat event carries its content once; the stored row keeps every copy."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json

import pytest

from _shared import operator_auth
from claude_jsonl_norm import normalize_claude_jsonl_records
from codex_rollout_norm import normalize_codex_rollout_records
from cursor_stream_norm import normalize_cursor_stream_records
from gemini_jsonl_norm import normalize_gemini_jsonl_records
from ingest import append_ingested_event
import server as server_module
from test_history_request_limit import STREAM, history

HOST, NAME = STREAM.split(":")
COPIES = {"source_record", "legacy_input_events", "tool_content"}


def _tool_results(uid, *texts):
    return normalize_claude_jsonl_records([{
        "type": "user", "uuid": uid, "timestamp": "2026-01-01T00:00:00Z",
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"{uid}-{i}", "is_error": bool(i % 2), "content": text}
            for i, text in enumerate(texts)
        ]},
    }], host=HOST, session_name=NAME)


async def _ingest(h, events, broadcast=None):
    async def quiet(_frame):
        pass

    return [await append_ingested_event(h.store, broadcast or quiet, event, recent_limit=500,
                                        sessions=h.server.sessions) for event in events]


def _without(event, *keys):
    return {**event, "raw": {key: value for key, value in event["raw"].items() if key not in keys}}


async def _receive(ws, kind):
    async with asyncio.timeout(5):
        while True:
            frame = json.loads(await ws.recv())
            if frame["type"] == kind:
                return frame


def _credential(h, client_kind):
    _, envelope = h.registry.issue(client_kind, label="Copy fixture")
    return operator_auth.decode_envelope(envelope)


@pytest.mark.parametrize("client_kind", ["pentacle-mobile", "pentacle"], ids=["phone", "desktop"])
def test_live_history_and_inspect_carry_tool_content_once(tmp_path, client_kind):
    async def run():
        async with history(tmp_path) as h:
            text = "large result 雪\n" * 2048
            event, = _tool_results("large", text)
            assert COPIES <= event["raw"].keys()
            async with h.connect(_credential(h, client_kind)) as ws:
                seq, = await _ingest(h, [event], h.server.broadcast)
                live = (await _receive(ws, "chat.event"))["event"]
                page, = await h.request(ws)
                await ws.send(json.dumps({"type": "inspect_stream", "request_id": "i", "stream_id": STREAM}))
                inspected = await _receive(ws, "inspect_stream.ok")

            stored = await h.store.fetch_session_event_tail(STREAM, limit=10)
            assert [row["daemon_seq"] for row in stored] == [seq]
            assert COPIES <= stored[0]["raw"].keys()
            assert stored[0]["raw"]["tool_content"] == text
            assert stored[0]["raw"]["source_record"]["message"]["content"][0]["content"] == text
            expected = json.loads(json.dumps(_without(stored[0], *COPIES)))
            for sent in (live, page["events"][0], inspected["recent_events"][0]):
                assert json.dumps(sent, ensure_ascii=False).count(json.dumps(text, ensure_ascii=False)[1:-1]) == 1
                assert sent == expected

    asyncio.run(run())


def test_live_copy_removal_runs_once_for_every_recipient(tmp_path, monkeypatch):
    async def run():
        calls = []
        original = getattr(server_module, "_strip_unread_raw_copies", None)
        monkeypatch.setattr(server_module, "_strip_unread_raw_copies",
                            lambda event: calls.append(event) or original(event), raising=False)
        async with history(tmp_path) as h:
            event, = _tool_results("shared", "one result")
            given = {**event, "daemon_seq": 1}
            before = deepcopy(given)
            async with h.connect(_credential(h, "pentacle-mobile")) as phone, h.connect() as desktop:
                await h.server.broadcast({"type": "chat.event", "event": given})
                for ws in (phone, desktop):
                    assert not COPIES & (await _receive(ws, "chat.event"))["event"]["raw"].keys()
            assert len(calls) == 1
            assert given == before

    asyncio.run(run())


def test_tool_content_that_differs_from_text_is_still_sent(tmp_path):
    async def run():
        async with history(tmp_path) as h:
            event = {"stream_id": STREAM, "kind": "TOOL_RESULT", "text": "shown", "daemon_seq": 1,
                     "raw": {"tool_content": "other", "source_record": {}}}
            async with h.connect() as ws:
                await h.server.broadcast({"type": "chat.event", "event": event})
                sent = (await _receive(ws, "chat.event"))["event"]
            assert sent["raw"] == {"tool_content": "other"}

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["claude", "codex", "gemini", "cursor"])
def test_every_normalizer_repeats_tool_text_exactly(tmp_path, provider):
    text = "line one\nline two 雪"
    who = {"host": HOST, "session_name": NAME}
    if provider == "claude":
        events = _tool_results("u", text)
    elif provider == "codex":
        events = normalize_codex_rollout_records([{"type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "c", "output": text}}], **who)
    elif provider == "gemini":
        events = normalize_gemini_jsonl_records([{"type": "gemini", "id": "g", "toolCalls": [
            {"id": "c", "name": "read", "args": {}, "result": text}]}], **who)
    else:
        events = normalize_cursor_stream_records([(1, {
            "type": "tool_call", "subtype": "completed", "call_id": "c",
            "tool_call": {"readToolCall": {"result": {"success": {"content": text}}}},
        })], session_id="s", **who)
    result, = [event for event in events if event["kind"] == "TOOL_RESULT"]
    assert result["raw"]["tool_content"] == result["text"] == text

    async def run():
        async with history(tmp_path) as h:
            await _ingest(h, [result])
            async with h.connect() as ws:
                page, = await h.request(ws)
            sent, = page["events"]
            assert sent["text"] == text
            assert "tool_content" not in sent["raw"]

    asyncio.run(run())


def test_history_page_that_was_cut_now_arrives_whole(tmp_path):
    async def run():
        async with history(tmp_path) as h:
            text = "x" * (300 * 1024)
            await _ingest(h, _tool_results("oversized", text))
            async with h.connect() as ws:
                frames = await h.request(ws)
            sent = [event["text"] for frame in frames for event in frame["events"]]
            assert [len(value) for value in sent] == [len(text)]
            assert sent == [text]
            assert [frame["type"] for frame in frames] == ["request_stream_events.ok"]

    asyncio.run(run())
