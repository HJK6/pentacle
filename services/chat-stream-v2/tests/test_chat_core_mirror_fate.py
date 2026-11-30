"""The append returns each committed row's mirror fate; the live mirror follows it.

A row with no mirror makes no mirror read at all. A mirrored row is fetched
once, by id, on the feature reader after its source frame. A row whose fate is
unknown keeps the lookup by source, on the feature reader. A failed fetch is
never "no mirror": the broadcast-failure report closes the composite stream.
"""

import asyncio
import hashlib
import json

import pytest

from ingest import _StreamIngest, append_ingested_event, broadcast_assistant_mirror
from store_host_transfer import TransferError
from main import assemble_server, assemble_sessions
from mirror_fixtures import _file_db_dir, file_db, mirror_fate_agreement  # noqa: F401
from store import ENTRY_DROPPED, STREAM_TOKEN_HASH_VERSION, FeatureReadTimeout, Store
from assistant_composite import AssistantComposite
from test_assistant_prose_mirror import (ASSISTANT, ROOT, _config, _operator_trigger, _set_durable_binding,
                                         _source_event)
from test_event_push import CURRENT_CODEX_ROLLOUT, _proven_codex_ev, _push as _host_push, _sink
from test_ingest import FIXTURES, _codex_ingest, _codex_row

MIRROR_ID = 999


class Recorder:
    """Names of the callables the store ran, on the writer and on the feature reader."""

    def __init__(self, store):
        self.writer, self.reader = [], []
        submit, read = store.submit, store.read_feature

        async def recorded_submit(fn, **kwargs):
            self.writer.append(getattr(fn, "__qualname__", repr(fn)))
            return await submit(fn, **kwargs)

        async def recorded_read(fn, **kwargs):
            self.reader.append(getattr(fn, "__qualname__", repr(fn)))
            return await read(fn, **kwargs)
        store.submit, store.read_feature = recorded_submit, recorded_read

    def mirror_reads(self, where):
        return [name for name in where if "assistant_mirror" in name]


def _frames():
    frames = []

    async def broadcast(frame):
        frames.append(frame)
    return frames, broadcast


async def _bound():
    store = Store(file_db())
    store.start()
    root = await store.open_session("fixture-root", "visible", provider="codex", pane_pid="4242")
    composite = AssistantComposite(store, config=_config(root["session_generation"]))
    await composite.ensure_projection()
    await _operator_trigger(store, composite)
    return store, composite


async def _append_root(store, broadcast, text, identity):
    event = {**_source_event(text), "raw": {"source_session_identity": "fixture-session", "message_id": identity}}
    return await append_ingested_event(
        store, broadcast, event, recent_limit=50,
        lifecycle=await store.fetch_open_session_lifecycle(ROOT, pane_pid="4242"))


def _chat(frames):
    return [(frame["event"]["stream_id"], frame["event"]["daemon_seq"]) for frame in frames
            if frame["type"] == "chat.event"]


def test_rows_without_a_mirror_make_no_mirror_read():
    async def go():
        store = Store(file_db())
        store.start()
        try:
            await store.open_session("fixture-root", "visible", provider="codex", pane_pid="4242")
            recorder, (frames, broadcast) = Recorder(store), _frames()
            for n in range(3):
                assert await _append_root(store, broadcast, f"unbound line {n}", f"unbound-{n}")
            assert recorder.mirror_reads(recorder.writer) == [] and recorder.mirror_reads(recorder.reader) == []
            assert len(_chat(frames)) == 3
        finally:
            store.stop()
    asyncio.run(go())


def test_a_mirrored_row_is_fetched_once_on_the_reader_after_its_source_frame():
    async def go():
        store, composite = await _bound()
        try:
            recorder, (frames, broadcast) = Recorder(store), _frames()
            seq = await _append_root(store, broadcast, "A proactive milestone", "mirrored-1")
            # Base's writer trips for this event, less only its lookup by source: one unchanged append.
            assert [name for name in recorder.writer if "mirror_fate_agreement" not in name] == [
                "Store.fetch_open_session_lifecycle.<locals>._op",
                "Store.append_session_events_lifecycle_cas.<locals>._op",
                "Store._reconcile_ingested_tell.<locals>.bind_send_occurrence",
                "Store.project_session_events.<locals>.<lambda>",
            ]
            assert recorder.mirror_reads(recorder.writer) == []
            assert recorder.mirror_reads(recorder.reader) == ["Store.assistant_mirror_event.<locals>._op"]
            [source, mirror] = _chat(frames)
            assert source == (ROOT, seq) and mirror[0] == ASSISTANT
            rows = [e for e in await store.fetch_session_event_tail(ASSISTANT, limit=50) if e["kind"] == "ASSIST_TEXT"]
            assert [row["daemon_seq"] for row in rows] == [mirror[1]]
            await composite.stop()
        finally:
            store.stop()
    asyncio.run(go())


def test_replay_gets_no_fate_no_read_and_no_frame():
    async def go():
        store, composite = await _bound()
        try:
            frames, broadcast = _frames()
            assert await _append_root(store, broadcast, "A proactive milestone", "replayed-1")
            recorder, before = Recorder(store), len(frames)
            assert await _append_root(store, broadcast, "A proactive milestone", "replayed-1") is None
            assert frames[before:] == [] and recorder.mirror_reads(recorder.reader + recorder.writer) == []
            await composite.stop()
        finally:
            store.stop()
    asyncio.run(go())


def test_first_mirror_from_a_rebound_source_is_delivered():
    async def go():
        store, composite = await _bound()
        try:
            seat = await store.open_session("fixture-newdesk", "visible", provider="codex", pane_pid="5252")
            await _set_durable_binding(store, "fixture-newdesk:visible", seat["session_generation"])
            await _operator_trigger(store, composite, identity="rebound-operator",
                                    stream_id="fixture-newdesk:visible", pane_pid="5252")
            frames, broadcast = _frames()
            event = {**_source_event("first from the new desk"), "stream_id": "fixture-newdesk:visible",
                     "raw": {"source_session_identity": "fixture-session", "message_id": "b-first"}}
            seq = await append_ingested_event(
                store, broadcast, event, recent_limit=50,
                lifecycle=await store.fetch_open_session_lifecycle("fixture-newdesk:visible", pane_pid="5252"))
            assert [stream for stream, _ in _chat(frames)] == ["fixture-newdesk:visible", ASSISTANT]
            assert _chat(frames)[0][1] == seq
            await composite.stop()
        finally:
            store.stop()
    asyncio.run(go())


def test_a_mirror_committed_before_unbind_is_delivered_after_it():
    async def go():
        store, composite = await _bound()
        try:
            fates = []
            event = {**_source_event("committed before the rebind"),
                     "raw": {"source_session_identity": "fixture-session", "message_id": "a-before"}}
            [seq] = await store.append_session_events_lifecycle_cas(
                [{"stream_id": ROOT, "event": event, "identity": "a-before",
                  "lifecycle": await store.fetch_open_session_lifecycle(ROOT, pane_pid="4242")}],
                limit=50, mirror_fates=fates)
            [fate] = fates
            assert fate is not None and fate[1] == ASSISTANT
            seat = await store.open_session("fixture-newdesk", "visible", provider="codex", pane_pid="5252")
            await _set_durable_binding(store, "fixture-newdesk:visible", seat["session_generation"])
            frames, broadcast = _frames()
            await broadcast_assistant_mirror(store, broadcast, seq, fate=fate)
            assert _chat(frames) == [(ASSISTANT, fate[0])]
            await composite.stop()
        finally:
            store.stop()
    asyncio.run(go())


def test_unknown_fate_keeps_the_lookup_by_source_on_the_reader():
    async def go():
        store, composite = await _bound()
        try:
            fates = []
            event = {**_source_event("looked up by source"),
                     "raw": {"source_session_identity": "fixture-session", "message_id": "unknown-1"}}
            [seq] = await store.append_session_events_lifecycle_cas(
                [{"stream_id": ROOT, "event": event, "identity": "unknown-1",
                  "lifecycle": await store.fetch_open_session_lifecycle(ROOT, pane_pid="4242")}],
                limit=50, mirror_fates=fates)
            recorder, (frames, broadcast) = Recorder(store), _frames()
            await broadcast_assistant_mirror(store, broadcast, seq)
            assert recorder.mirror_reads(recorder.reader) == ["Store.assistant_mirror_event_for_source.<locals>._op"]
            assert recorder.mirror_reads(recorder.writer) == []
            assert _chat(frames) == [(ASSISTANT, fates[0][0])]
            await composite.stop()
        finally:
            store.stop()
    asyncio.run(go())


def test_a_failed_fetch_closes_the_source_and_the_composite():
    async def go():
        store, composite = await _bound()
        try:
            frames, broadcast = _frames()

            async def failing(event_id):
                raise RuntimeError("feature reader failed")
            store.assistant_mirror_event = failing
            with pytest.raises(RuntimeError):
                await _append_root(store, broadcast, "A proactive milestone", "fetch-fails")
            [closed] = [frame for frame in frames if frame["type"] == "chat.broadcast_failed"]
            assert set(closed["stream_ids"]) == {ROOT, ASSISTANT}
            await composite.stop()
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("known", [True, False], ids=["known_timeout", "unknown_timeout"])
def test_a_mirror_read_timeout_reports_the_streams_it_knows(known):
    async def go():
        store, composite = await _bound()
        try:
            frames, broadcast = _frames()

            if not known:
                _fated(store, lambda sequences: sequences, lambda _: [])
            reads = []

            async def failing(fn, **kwargs):
                reads.append(fn.__qualname__)
                raise FeatureReadTimeout("feature reader failed")

            store.read_feature = failing
            with pytest.raises(FeatureReadTimeout):
                await _append_root(store, broadcast, "A proactive milestone", "fetch-fails")
            [closed] = [frame for frame in frames if frame["type"] == "chat.broadcast_failed"]
            if known:
                assert reads == ["Store.assistant_mirror_event.<locals>._op"]
                assert set(closed["stream_ids"]) == {ROOT, ASSISTANT}
            else:
                assert reads == ["Store.assistant_mirror_event_for_source.<locals>._op"] * 2
                assert closed["stream_ids"] == [ROOT]
            assert [stream for stream, _ in _chat(frames)] == [ROOT]
            await composite.stop()
        finally:
            store.stop()
    asyncio.run(go())


# The batch sites, with the writer's fates set by the test: alignment and order.

def _fated(store, results, fates):
    """Commit the batch for real, then report `results(seqs)` and `fates(seqs)` as the writer would."""
    real = store.append_session_events_lifecycle_cas

    async def append(entries, *, limit, commit_gaps_ms=None, mirror_fates=None):
        sequences = await real(entries, limit=limit, commit_gaps_ms=commit_gaps_ms)
        if mirror_fates is not None:
            mirror_fates.extend(fates(sequences))
        return results(sequences)
    store.append_session_events_lifecycle_cas = append


def _fetch(store, calls, *, fail=False):
    async def fetch(event_id):
        calls.append(event_id)
        if fail:
            raise RuntimeError("feature reader failed")
        return {"stream_id": ASSISTANT, "kind": "ASSIST_TEXT", "text": "mirror", "daemon_seq": event_id}
    store.assistant_mirror_event = fetch


@pytest.mark.parametrize("fail", [False, True], ids=["delivered", "fetch_fails"])
def test_event_push_aligns_fates_over_dropped_and_replayed_rows(fail):
    host, sid = "hostx", "hostx:v2-codex-live"

    async def go():
        store = Store(file_db())
        store.start()
        try:
            await store.open_session(host, "v2-codex-live", visibility="visible", provider="codex", pane_pid="8123")
            ep, casts, _alerts = _sink(store, sessions=assemble_sessions(store, local_host=host))
            _fated(store, lambda seqs: [ENTRY_DROPPED, None, seqs[2]], lambda seqs: [None, None, (MIRROR_ID, ASSISTANT)])
            calls = []
            _fetch(store, calls, fail=fail)
            result = await ep.handle_push(_host_push(ep, [
                _proven_codex_ev(CURRENT_CODEX_ROLLOUT, n, stream_id=sid) for n in (1, 2, 3)], host=host))
            assert calls == [MIRROR_ID]
            chat = [(f["event"]["stream_id"], f["event"].get("daemon_seq")) for f in casts if f["type"] == "chat.event"]
            if fail:
                assert result["type"] == "event.push.error" and result["error"] == "ingest_failed"
                [closed] = [f for f in casts if f["type"] == "chat.broadcast_failed"]
                assert set(closed["stream_ids"]) == {sid, ASSISTANT}
                assert [stream for stream, _ in chat] == [sid]
            else:
                assert result["type"] == "event.push.ok"
                assert [stream for stream, _ in chat] == [sid, ASSISTANT] and chat[1] == (ASSISTANT, MIRROR_ID)
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("fail", [False, True], ids=["delivered", "fetch_fails"])
def test_codex_batch_aligns_fates_and_sends_the_mirror_after_its_source(fail):
    async def go():
        store = Store(file_db())
        store.start()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            frames, broadcast = _frames()
            _fated(store, lambda seqs: seqs, lambda seqs: [None] * (len(seqs) - 1) + [(MIRROR_ID, ASSISTANT)])
            calls = []
            _fetch(store, calls, fail=fail)
            state = _StreamIngest()
            appended = await _codex_ingest(store, broadcast)._ingest_stream(
                await _codex_row(store, FIXTURES / "codex_rollout_first_turn.jsonl"), state, 500)
            assert calls == [MIRROR_ID]
            streams = [f["event"]["stream_id"] for f in frames if f["type"] == "chat.event"]
            if fail:
                assert appended == 0 and state.offset == 0
                [closed] = [f for f in frames if f["type"] == "chat.broadcast_failed"]
                assert set(closed["stream_ids"]) == {"h:v2-codex", ASSISTANT}
                assert ASSISTANT not in streams
            else:
                assert appended > 0 and streams[-1] == ASSISTANT and streams[:-1] == ["h:v2-codex"] * appended
        finally:
            store.stop()
    asyncio.run(go())



def test_the_legacy_append_writes_no_mirror_and_reports_none():
    """A mirror write added to append_session_event must report its fate, or this fails."""
    async def go():
        store, composite = await _bound()
        try:
            fates = []
            event = {**_source_event("legacy append"),
                     "raw": {"source_session_identity": "fixture-session", "message_id": "legacy-1"}}
            seq = await store.append_session_event(ROOT, event, identity="legacy-1", limit=50, mirror_fates=fates)
            assert isinstance(seq, int) and fates == [None]
            assert await store.submit(lambda conn: Store._mirror_event_for_source_conn(conn, seq)) is None
            assert [e for e in await store.fetch_session_event_tail(ASSISTANT, limit=50) if e["kind"] == "ASSIST_TEXT"] == []
            await composite.stop()
        finally:
            store.stop()
    asyncio.run(go())


class _LocalPeer:
    remote_address = ("127.0.0.1", 12345)


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale_generation"])
def test_a_seat_token_event_push_runs_without_the_actor_lock(stale):
    """event.push is a satellite verb: its mirror reads never wait under a seat's actor lock."""
    token = "synthetic-event-push-seat-token"

    async def go():
        store = Store(file_db())
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="h")
            row = await sessions.open("h", "v2-seat", provider="codex")
            await store.grant_stream_token("h", "v2-seat", hashlib.sha256(token.encode()).hexdigest(),
                                           STREAM_TOKEN_HASH_VERSION)
            server = assemble_server(store=store, sessions=sessions)
            actor = ("h:v2-seat", row["session_generation"])
            checked, held = [], []
            require = store.require_current_actor

            async def require_current(*args):
                checked.append(args)
                if stale:
                    raise TransferError("actor_generation_changed")
                return await require(*args)
            store.require_current_actor = require_current

            async def probe(msg):
                held.append(server.host_transfer.actor_lock(actor).locked())
                return {"type": "event.push.ok", "request_id": msg.get("request_id")}
            server.handlers["event.push"] = probe
            msg = {"type": "event.push", "request_id": 1, "from_stream_id": "h:v2-seat", "stream_token": token}
            [reply] = await server._dispatch(json.dumps(msg), websocket=_LocalPeer())
            assert checked and checked[0] == actor
            if stale:
                assert held == [] and reply["type"] != "event.push.ok"
            else:
                assert reply["type"] == "event.push.ok" and held == [False]
        finally:
            store.stop()
    asyncio.run(go())
