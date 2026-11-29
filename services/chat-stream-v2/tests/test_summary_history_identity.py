"""Receipt-word gaps 4 and 5: preview source identity and history generation."""
import asyncio
import json
from types import SimpleNamespace

import pytest

import server as server_module
from assistant_composite import AssistantComposite
from server import STREAM_EVENTS_FRAME_BUDGET_BYTES, Server
from main import assemble_server
from sessions import Sessions
from main import assemble_sessions
from store import Store
from test_connection_logging import connected, daemon, signed_hello  # noqa: F401
from test_session_summary_preview import CREATED, event as preview_event, registry
from test_store_wire_history import BIRTH, GEN, HOST, TARGET, authenticate, dispatch, event, events, open_history

CURRENT_BIRTH = "2026-09-02T00:00:00Z"
CURRENT_GEN = "history-current"
PREVIEW_MARKER = "[Event truncated for backfill; original retained by daemon.]"


def source(row):
    return row.get("summary_source_event")


async def frames_for(daemon, socket, **fields):
    iterator = await dispatch(daemon, socket, **fields)
    assert hasattr(iterator, "__aiter__"), iterator
    return [json.loads(frame.payload) async for frame in iterator]


def assert_labelled(frames, generation):
    assert frames and frames[-1]["type"] == "request_stream_events.ok", frames
    for frame in frames:
        assert frame["request_id"] == "fixture-history" and frame["stream_id"] == TARGET
        assert frame.get("session_generation") == generation, (
            "history frame lost its lifecycle generation", frame["type"])


# -- Gap 4: summary_source_event ------------------------------------------------


def test_summary_source_is_the_event_the_preview_selected():
    sessions = registry()
    sessions.apply_genuine_activity_event("fixture:chat", preview_event("First", seq=4))
    assert source(sessions.list_open()[0]) == {"daemon_seq": 4}
    # Noise and a later-sequence event with an older timestamp do not take over.
    sessions.apply_genuine_activity_event("fixture:chat", preview_event("Tool", "TOOL_USE", seq=5,
        timestamp="2026-10-26T02:00:00Z"))
    sessions.apply_genuine_activity_event("fixture:chat", preview_event("Older", seq=6,
        timestamp="2026-10-26T00:30:00Z"))
    row = sessions.list_open()[0]
    assert (row["last_text"], source(row)) == ("First", {"daemon_seq": 4})
    # Repeated text with a new durable event moves the identity on its own.
    sessions.apply_genuine_activity_event("fixture:chat", preview_event("First", seq=7,
        timestamp="2026-10-26T01:00:01Z"))
    row = sessions.list_open()[0]
    assert (row["last_text"], source(row)) == ("First", {"daemon_seq": 7})
    assert all(not key.startswith("_last_message") for key in row)
    # A selected event without a durable sequence leaves the source absent.
    sessions.apply_genuine_activity_event("fixture:chat", {**preview_event("Unsequenced",
        timestamp="2026-10-26T01:00:02Z"), "daemon_seq": None})
    row = sessions.list_open()[0]
    assert row["last_text"] == "Unsequenced" and "summary_source_event" not in row
    # A new lifecycle clears the identity with the text.
    sessions.apply_genuine_activity_event("fixture:chat", preview_event("Again", seq=8,
        timestamp="2026-10-26T01:00:03Z"))
    sessions._cache({**sessions.get("fixture:chat"), "session_generation": "generation-b"})
    row = sessions.list_open()[0]
    assert "last_text" not in row and "summary_source_event" not in row


def test_composite_publication_row_sets_the_source_through_the_same_setter():
    sessions = registry()
    composite = SimpleNamespace(sessions=sessions, config=SimpleNamespace(stream_id="fixture:chat"))
    AssistantComposite._advance_summary(composite, preview_event("Published reply", seq=41))
    row = sessions.list_open()[0]
    assert (row["last_text"], source(row)) == ("Published reply", {"daemon_seq": 41})
    for seq in (0, -3, True, "42"):
        AssistantComposite._advance_summary(composite, {**preview_event("Bad", timestamp="2026-10-26T01:00:09Z"),
                                                        "daemon_seq": seq})
        assert "summary_source_event" not in sessions.list_open()[0], seq


def test_summary_source_wire_list_snapshot_inventory_and_restart(tmp_path):
    import websockets
    from ingest import append_ingested_event
    from inventory import InventoryEmitter

    async def receive(socket, frame_type):
        async with asyncio.timeout(3):
            while True:
                frame = json.loads(await socket.recv())
                if frame["type"] == frame_type:
                    return frame

    async def newest(store):
        return (await store.fetch_session_event_tail("fixture:chat", limit=1))[-1]["daemon_seq"]

    async def run():
        database = tmp_path / "wire.db"
        seen = {}
        for restart in (False, True):
            store = Store(str(database))
            store.start()
            server = emitter = None
            try:
                sessions = assemble_sessions(store, local_host="fixture")
                if not restart:
                    await sessions.open("fixture", "chat", provider="claude", created_at=CREATED)
                    await sessions.open("fixture", "empty", provider="claude", created_at=CREATED)
                    await store.append_session_event("fixture:chat", preview_event("Same"), identity="first",
                                                     limit=500)
                await sessions.refresh()
                server = assemble_server(port=0, store=store, sessions=sessions, local_host="fixture")
                server.inventory_ready.set()
                port = await server.bind()
                emitter = InventoryEmitter(sessions, server.broadcast, min_interval_s=0)
                for events_mode in ("summary", "full"):
                    async with websockets.connect(f"ws://127.0.0.1:{port}") as socket:
                        await socket.send(json.dumps({"type": "hello", "client": "summary-source-test",
                            "subscribe": {"all": True, "include_subagents": True, "events_mode": events_mode}}))
                        snapshot = await receive(socket, "snapshot")
                        assert snapshot["capabilities"]["summary_source_event"] is True
                        assert snapshot["capabilities"]["history_session_generation"] is True
                        rows = {row["stream_id"]: row for row in snapshot["sessions"]}
                        assert "summary_source_event" not in rows["fixture:empty"]
                        await socket.send(json.dumps({"type": "list_sessions", "request_id": "list"}))
                        listed = await receive(socket, "list_sessions.ok")
                        listed_row = next(row for row in listed["active"] if row["stream_id"] == "fixture:chat")
                        expected = {"daemon_seq": await newest(store)}
                        assert source(rows["fixture:chat"]) == source(listed_row) == expected, (
                            "summary source differs from its durable event", events_mode)
                        seen.setdefault(restart, expected)
                        if not restart and events_mode == "summary":
                            # Same words, new durable event: only the identity changes.
                            await append_ingested_event(store, server.broadcast,
                                preview_event("Same", seq=2, timestamp="2026-10-26T01:00:01Z"),
                                recent_limit=500, sessions=sessions)
                            await emitter.emit_if_changed(immediate=True)
                            inventory = await receive(socket, "session.inventory")
                            row = next(row for row in inventory["sessions"] if row["stream_id"] == "fixture:chat")
                            updated = {"daemon_seq": await newest(store)}
                            assert updated != expected and row["last_text"] == "Same"
                            assert source(row) == updated, "identity-only change did not reach inventory"
                            seen[restart] = updated
            finally:
                if emitter and emitter._flush_task is not None:
                    emitter._flush_task.cancel()
                    await asyncio.gather(emitter._flush_task, return_exceptions=True)
                if server:
                    await server.close()
                store.stop()
        assert seen[True] == seen[False], "restart rebuilt a different summary source"
    asyncio.run(run())


def test_summary_source_inventory_byte_receipt():
    """Mobile compact rows are unchanged; other summary rows gain one bounded member."""
    rows = 30
    before = [{"stream_id": f"fixture:chat-{n}", "host": "fixture", "session_name": f"chat-{n}",
               "last_text": "Preview", "last_kind": "ASSIST_TEXT", "session_generation": "g" * 32}
              for n in range(rows)]
    after = [{**row, "summary_source_event": {"daemon_seq": 10_000_000 + n}} for n, row in enumerate(before)]

    def inventory_bytes(sessions, *, mobile):
        projected = Server._summary_snapshot_sessions(sessions, mobile=mobile)
        return len(server_module._encode_frame({"type": "session.inventory", "sessions": projected}).encode())

    member = len(b',"summary_source_event":{"daemon_seq":10000000}')
    assert inventory_bytes(after, mobile=True) == inventory_bytes(before, mobile=True)
    assert Server._summary_snapshot_sessions(after, mobile=True) == Server._summary_snapshot_sessions(before, mobile=True)
    assert inventory_bytes(after, mobile=False) - inventory_bytes(before, mobile=False) == rows * member == 30 * 47


# -- Gap 5: session_generation on history replies -----------------------------


@pytest.mark.asyncio
async def test_every_history_success_frame_carries_the_read_generation(daemon):
    store = daemon.store
    await open_history(store)
    seqs = [await event(store, f"row {n}") for n in range(3)]
    await daemon.sessions.refresh()
    assert daemon.sessions.get(TARGET)["session_generation"] == GEN
    async with connected(daemon) as (socket, welcome, _):
        await authenticate(daemon, socket, welcome)
        chunked = await frames_for(daemon, socket, limit=3, chunk_limit=1)
        direct = await frames_for(daemon, socket, limit=3, chunk_limit=0)
        zero = await frames_for(daemon, socket, limit=0, chunk_limit=0)
        zero_chunked = await frames_for(daemon, socket, limit=0, chunk_limit=1)
        empty = await frames_for(daemon, socket, limit=3, before_daemon_seq=seqs[0])
    assert [frame["type"] for frame in chunked] == ["request_stream_events.chunk"] * 3 + ["request_stream_events.ok"]
    assert [e["daemon_seq"] for e in events(chunked)] == list(reversed(seqs))
    assert [frame["type"] for frame in direct] == ["request_stream_events.ok"]
    assert [e["daemon_seq"] for e in events(direct)] == seqs
    for frames in (chunked, direct, zero, zero_chunked, empty):
        assert_labelled(frames, GEN)
    for frames in (zero, zero_chunked, empty):
        assert [(frame["type"], frame["events"], frame["complete"]) for frame in frames] == [
            ("request_stream_events.ok", [], True)]


@pytest.mark.asyncio
async def test_page_read_before_reopen_keeps_its_generation_and_never_mixes(daemon, monkeypatch):
    store = daemon.store
    await open_history(store)
    seqs = [await event(store, f"first lifecycle {n}") for n in range(3)]
    await daemon.sessions.refresh()
    original = store.fetch_session_event_page
    read = []

    async def reopen_after_first_page(*args, **kwargs):
        page = await original(*args, **kwargs)
        read.append(page.session_generation)
        if len(read) == 1:
            # The first page's snapshot is taken; a new lifecycle opens before it is sent.
            await open_history(store, created_at=CURRENT_BIRTH, generation=CURRENT_GEN)
        return page

    async with connected(daemon) as (socket, welcome, _):
        await authenticate(daemon, socket, welcome)
        monkeypatch.setattr(store, "fetch_session_event_page", reopen_after_first_page)
        frames = await frames_for(daemon, socket, limit=3, chunk_limit=1)
        monkeypatch.undo()
        await daemon.sessions.refresh()
        fresh = await frames_for(daemon, socket, limit=3, chunk_limit=1)
    assert read == [GEN, CURRENT_GEN]
    assert [frame["type"] for frame in frames] == ["request_stream_events.chunk", "request_stream_events.error"], (
        "a lifecycle change between pages did not end the request with an error", frames)
    assert frames[0]["session_generation"] == GEN
    assert [e["daemon_seq"] for e in frames[0]["events"]] == [seqs[-1]]
    assert "session_generation" not in frames[1]
    assert_labelled(fresh, CURRENT_GEN)
    assert events(fresh) == []


@pytest.mark.asyncio
async def test_authorized_history_labels_its_checkpoint_and_refusals_are_unchanged(daemon):
    store = daemon.store
    await open_history(store)
    original = await event(store, "original lifecycle")
    [binding] = await store.bind_chat_checkpoints(HOST, [{
        "stream_id": TARGET, "session_created_at": BIRTH, "generation": GEN, "pane_pid": "123",
        "native_session_id": "fixture-native", "file_digest": "a" * 64, "provider": "claude",
        "start_offset": 0, "next_offset": 0,
    }])
    assert binding["status"] == "bound"
    await open_history(store, created_at=CURRENT_BIRTH, generation=CURRENT_GEN)
    current = await event(store, "current lifecycle")
    await daemon.sessions.refresh()
    async with connected(daemon) as (socket, welcome, _):
        await authenticate(daemon, socket, welcome)
        historical = await frames_for(daemon, socket, generation=GEN, limit=2)
        live = await frames_for(daemon, socket, limit=2)
    assert_labelled(historical, GEN)
    assert [e["daemon_seq"] for e in events(historical)] == [original]
    assert_labelled(live, CURRENT_GEN)
    assert [e["daemon_seq"] for e in events(live)] == [current]
    async with connected(daemon) as (socket, welcome, _):
        _, hello = signed_hello(daemon, welcome, client="pentacle-mobile", scope={"stream": TARGET})
        assert (await socket.rpc(hello))["type"] in {"hello", "ready"}
        refused = await socket.rpc({"type": "request_stream_events", "stream_id": TARGET,
                                    "generation": GEN, "limit": 2})
    assert refused["type"] == "request_stream_events.error" and refused["error_code"] == "scope_denied", refused
    assert "session_generation" not in refused


@pytest.mark.asyncio
async def test_work_lane_history_labels_the_lifecycle_it_actually_read(daemon, monkeypatch):
    store = daemon.store
    await open_history(store)
    await event(store, "requested lifecycle")
    await open_history(store, created_at=CURRENT_BIRTH, generation=CURRENT_GEN)
    current = await event(store, "current lifecycle")
    await daemon.sessions.refresh()

    async def not_recovered(*_args):
        return False

    async def lane_readable(*_args):
        return True

    monkeypatch.setattr(store, "chat_history_readable", not_recovered)
    monkeypatch.setattr(daemon, "_work_lane_history_readable", lane_readable)
    async with connected(daemon) as (socket, welcome, _):
        await authenticate(daemon, socket, welcome)
        frames = await frames_for(daemon, socket, generation=GEN, limit=2)
    assert [e["daemon_seq"] for e in events(frames)] == [current]
    assert_labelled(frames, CURRENT_GEN)


def test_generation_is_measured_inside_the_frame_budget():
    generation = "g" * 32
    parts = {
        label: server_module._event_frame_parts(frame_type="request_stream_events.chunk", request_id="r",
                                                stream_id=TARGET, complete=False, session_generation=value)
        for label, value in (("plain", None), ("labelled", generation))
    }
    base = {label: len(prefix) + len(suffix) for label, (prefix, suffix) in parts.items()}
    assert base["labelled"] - base["plain"] == len(b',"session_generation":""') + len(generation)
    filler = {"stream_id": TARGET, "kind": "ASSIST_TEXT", "daemon_seq": 7, "text": ""}
    room = STREAM_EVENTS_FRAME_BUDGET_BYTES - base["plain"] - len(server_module._json_bytes(filler))
    filler["text"] = "é" * (room // 2) + "a" * (room % 2)
    [plain] = server_module._assemble_event_frames([filler], request_id="r", stream_id=TARGET, force_chunks=True)
    assert plain.wire_bytes == len(plain.payload.encode()) == STREAM_EVENTS_FRAME_BUDGET_BYTES
    assert json.loads(plain.payload)["events"][0]["text"] == filler["text"]
    [labelled] = server_module._assemble_event_frames([filler], request_id="r", stream_id=TARGET,
                                                      force_chunks=True, session_generation=generation)
    body = json.loads(labelled.payload)
    assert labelled.wire_bytes == len(labelled.payload.encode()) <= STREAM_EVENTS_FRAME_BUDGET_BYTES
    assert body["session_generation"] == generation
    assert body["events"][0]["text"].endswith(PREVIEW_MARKER)
    assert filler["text"].startswith(body["events"][0]["text"].partition("\n\n")[0])
