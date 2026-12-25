"""Receipt indexing and replay pacing preserve original intake effects."""
import asyncio
from copy import deepcopy
import json
import secrets

import pytest

from ingest import Ingest, IngestConfig, _close_stream, append_ingested_event
from routing_integrity import RoutingIntegrity
from sessions import Sessions
from main import assemble_sessions
import push_keys
from store import (EVENT_PUSH_HOLD_KEY, EVENT_PUSH_KEY_REFS_KEY, EVENT_PUSH_LITERAL_HOST_PREFIX,
                   EVENT_PUSH_LITERAL_SECRET_KEY, Store)
from store_call_diag import call_name


STAMP = "2026-10-01T00:00:00Z"


def records(provider, count=6):
    result = []
    if provider == "codex":
        result.append({"type": "session_meta", "payload": {"id": "native"}})
    for i in range(count):
        if provider == "claude":
            result.append({"type": "assistant", "uuid": f"record-{i}",
                           "sessionId": "native", "timestamp": STAMP,
                           "message": {"role": "assistant", "content": [
                               {"type": "text", "text": f"output {i}"}]}})
        else:
            result.append({"type": "response_item", "timestamp": STAMP,
                           "payload": {"type": "message", "id": f"record-{i}",
                                       "role": "assistant", "content": [
                                           {"type": "output_text", "text": f"output {i}"}]}})
    return result


async def fixture(path, provider):
    store = Store(":memory:")
    store.start()
    sessions = assemble_sessions(store, local_host="fixture")
    await sessions.open("fixture", "replay", provider=provider, jsonl_path=str(path),
                        pane_pid="4321", claude_session_id="native",
                        session_generation="fixed-generation")
    return store, sessions


async def drop_proof_index(store):
    # Compare identical effects and ordering through the original table scan.
    await store.submit(lambda c: (c.execute("DROP INDEX idx_history_receipt_proof_wire"), c.commit()))


def pump_for(store, sessions, frames, *, limit=500):
    async def broadcast(frame):
        frames.append(deepcopy(frame))
    routing = RoutingIntegrity(store, sessions, broadcast=broadcast)
    return Ingest(store, sessions, None, broadcast, local_host="fixture",
                  recent_limit=500, config=IngestConfig(max_events_per_pass=limit),
                  routing_integrity=routing)


async def drain(pump, path):
    for _ in range(100):
        await pump.run_pass()
        state = pump._streams["fixture:replay"]
        assert not state.failures
        if state.offset == path.stat().st_size:
            return
    pytest.fail("finite transcript failed to drain")


def close_pump(pump):
    for state in pump._streams.values():
        _close_stream(state)


def write(path, items):
    path.write_text("".join(json.dumps(record) + "\n" for record in items))


PIN_KEY = "event_push.target_sha"
FAKE_BEARER_REF = "ssm:/fixture/event-push/bearer:1"
FAKE_HOST_REF = "ssm:/fixture/event-push/host-fixture:1"
# Read once per push: the hold, uncached (desk ruling), then the target pin.
PUSH_READS = [EVENT_PUSH_HOLD_KEY, PIN_KEY]
# The key-state refresh: the first push, a hold change, or after KEY_STATE_TTL_S.
KEY_REFRESH_READS = [EVENT_PUSH_HOLD_KEY, EVENT_PUSH_KEY_REFS_KEY, EVENT_PUSH_LITERAL_SECRET_KEY,
                     EVENT_PUSH_LITERAL_HOST_PREFIX + "fixture"]


class _FakePushKeys:
    """The push_keys interface with made-up values: it never reads SSM, a file or the environment."""
    PushKeyError = push_keys.PushKeyError
    parse_refs_row = staticmethod(push_keys.parse_refs_row)
    refs_digest = staticmethod(push_keys.refs_digest)

    def __init__(self, values):
        self.values = values

    def literal_env_names(self):
        return []

    def load(self, ref, *, role):
        return self.values[ref]


async def push_sink(store):
    """The shared push fixture, measured on the real key path: a fake loader and valid fake references."""
    from test_event_push import _sink
    sink, casts, _ = _sink(store)
    bearer = "fixture-" + secrets.token_hex(16)
    sink.keys = _FakePushKeys({FAKE_BEARER_REF: bearer, FAKE_HOST_REF: "fixture-" + secrets.token_hex(16)})
    del sink._secret  # the shared fixture stubs it; use the loader instead
    await store.put(EVENT_PUSH_KEY_REFS_KEY, json.dumps(
        {"secret": FAKE_BEARER_REF, "host_secret": {"fixture": FAKE_HOST_REF}}))
    return sink, casts, bearer


def named_gets(store, patch, keys):
    """Record the kv key of every Store.get, while `patch` is active."""
    original = store.get

    async def get(key):
        keys.append(key)
        return await original(key)
    patch.setattr(store, "get", get)


async def replay_through(ingress, store, lifecycle, frames):
    if ingress == "push":
        from test_event_push import _push
        sink, casts, bearer = await push_sink(store)

        async def append(event):
            if event["provider"] == "codex":
                event = {**event, "source_pane_pid": lifecycle["pane_pid"]}
            host, _, _ = event["stream_id"].partition(":")
            ack = await sink.handle_push(_push(sink, [event], host=host, secret=bearer))
            assert ack["type"] == "event.push.ok" and not ack["dropped"], ack
            frames.extend(casts)
            casts.clear()
            return ack["inserted"]
        return append

    async def broadcast(frame):
        frames.append(frame)

    async def append(event):
        seq = await append_ingested_event(store, broadcast, event, recent_limit=500, lifecycle=lifecycle)
        return int(seq is not None)
    return append


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_stored_output_replay_skips_prepare_and_keeps_wire_binding(tmp_path, provider):
    async def run():
        path = tmp_path / "transcript.jsonl"
        write(path, records(provider, 30))
        store, sessions = await fixture(path, provider)
        frames = []
        first = pump_for(store, sessions, frames)
        replay = None
        try:
            await drain(first, path)
            before = await store.fetch_session_event_tail("fixture:replay", limit=500)
            close_pump(first)
            frames.clear()
            calls = []
            store.call_diag.record = lambda name, *args: calls.append(name)
            replay = pump_for(store, sessions, frames)
            await drain(replay, path)
            after = await store.fetch_session_event_tail("fixture:replay", limit=500)
            assert before == after
            assert not [f for f in frames if f["type"] == "chat.event"]
            assert not any("prepare_native_input_events" in name for name in calls)
            assert any("bind_send_occurrence" in name for name in calls)
        finally:
            close_pump(first)
            if replay is not None:
                close_pump(replay)
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("ingress", ["local", "push"])
# An inserted row's mirror lookup no longer runs on the writer: its fate comes from the append.
@pytest.mark.parametrize("kind,text,raw,expected", [
    pytest.param("USER", "some input", {}, (5, 4), id="user"),
    pytest.param("TELL", "some input", {"tell_id": "fixture-tell"}, (6, 5), id="tell"),
    pytest.param("TELL", None, {"tell_id": "fixture-tell"}, (4, 3), id="tell-without-wire"),
    pytest.param("ASSIST_TEXT", "some output", {}, (3, 2), id="output"),
    pytest.param("TOOL_USE", None, {}, (2, 1), id="non-wire"),
    pytest.param("TOOL_USE", None, {"peer_wire_text": "wire"}, (3, 2), id="raw-wire"),
])
def test_ingest_writer_trips_by_event_kind(tmp_path, ingress, kind, text, raw, expected, monkeypatch, record_property):
    async def run():
        store, _ = await fixture(tmp_path / "transcript.jsonl", "claude")
        frames = []
        calls = []
        gets = []
        original = store.submit

        async def count(fn, **options):
            calls.append(call_name(fn))
            return await original(fn, **options)

        try:
            target = "fixture:replay"
            lifecycle = await store.fetch_open_session_lifecycle(target, pane_pid="4321")
            assert lifecycle is not None
            append = await replay_through(ingress, store, lifecycle, frames)
            event = {"kind": kind, "text": text, "stream_id": target, "provider": "claude",
                     "timestamp": STAMP, "raw": {"jsonl_record_uuid": "one", **raw}}
            with monkeypatch.context() as patch:
                patch.setattr(store, "submit", count)
                named_gets(store, patch, gets)
                assert await append(event) == 1
            inserted_calls, inserted_gets = calls.copy(), gets.copy()
            calls.clear()
            gets.clear()
            before = await store.fetch_session_event_tail(target, limit=500)
            with monkeypatch.context() as patch:
                patch.setattr(store, "submit", count)
                named_gets(store, patch, gets)
                assert await append(event) == 0
            assert await store.fetch_session_event_tail(target, limit=500) == before
            assert len(frames) == 1
            counts = len(inserted_calls), len(calls)
            record_property("writer_trips_insert_duplicate", json.dumps(counts))
            record_property("named_gets_insert_duplicate", json.dumps([inserted_gets, gets]))
            if ingress == "push":
                # Every push reads PUSH_READS and records arrival and completion (2 writes). The first
                # push also refreshes the key state; the duplicate, inside KEY_STATE_TTL_S, does not.
                assert inserted_gets == PUSH_READS[:1] + KEY_REFRESH_READS + PUSH_READS[1:], inserted_gets
                assert gets == PUSH_READS, gets
                expected_count = (expected[0] + 2 + len(inserted_gets), expected[1] + 2 + len(gets))
            else:
                assert inserted_gets == gets == [], {"insert": inserted_gets, "duplicate": gets}
                expected_count = expected
            assert counts == expected_count, {"insert": inserted_calls, "duplicate": calls}
        finally:
            store.stop()
    asyncio.run(run())


def test_push_hold_set_between_pushes_refuses_the_next_push_inside_the_key_cache(tmp_path):
    """A hold written between two pushes, well inside KEY_STATE_TTL_S, refuses the second push
    before any write: the hold is read on every push, never from the key-state cache."""
    from test_event_push import _push

    async def run():
        store, _ = await fixture(tmp_path / "transcript.jsonl", "claude")
        try:
            sink, _, bearer = await push_sink(store)
            first = {"kind": "USER", "text": "before the hold", "stream_id": "fixture:replay", "provider": "claude",
                     "timestamp": STAMP, "raw": {"jsonl_record_uuid": "hold-one"}}
            ack = await sink.handle_push(_push(sink, [first], host="fixture", secret=bearer))
            assert ack["type"] == "event.push.ok" and ack["inserted"] == 1, ack
            tail = await store.fetch_session_event_tail("fixture:replay", limit=500)
            await store.put(EVENT_PUSH_HOLD_KEY, "switch")
            second = {**first, "text": "after the hold", "raw": {"jsonl_record_uuid": "hold-two"}}
            assert (await sink.handle_push(_push(sink, [second], host="fixture", secret=bearer)))["error"] == "event_push_held"
            assert await store.fetch_session_event_tail("fixture:replay", limit=500) == tail
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("missing", [(), (0,), (3,), (5,), (0, 3, 5)])
def test_mixed_replay_matches_original_rows_messages_and_state(tmp_path, monkeypatch, provider, missing):
    import store as store_module
    import store_usage
    monkeypatch.setattr(store_module.time, "time", lambda: 1790812800.0)
    monkeypatch.setattr(store_module, "iso_now", lambda: STAMP)
    monkeypatch.setattr(store_usage, "iso_now", lambda: STAMP)

    async def run(baseline):
        path = tmp_path / "transcript.jsonl"
        write(path, records(provider))
        store, sessions = await fixture(path, provider)
        if baseline:
            await drop_proof_index(store)
        frames = []
        seed = pump_for(store, sessions, frames)
        replay = None
        try:
            await drain(seed, path)
            close_pump(seed)
            def remove(conn):
                rows = conn.execute("SELECT event_id FROM session_event_tail "
                                    "WHERE stream_id=? ORDER BY event_id", ("fixture:replay",)).fetchall()
                maximum = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='session_event_tail'").fetchone()[0]
                for i in missing:
                    conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (rows[i][0],))
                conn.commit()
                return maximum
            maximum = await store.submit(remove)
            frames.clear()
            replay = pump_for(store, sessions, frames, limit=2)
            await drain(replay, path)
            rows = await store.fetch_session_event_tail("fixture:replay", limit=500)
            new_ids = [r["daemon_seq"] for r in rows if r["daemon_seq"] > maximum]
            assert len(new_ids) == len(missing)
            assert new_ids == sorted(set(new_ids))
            ranks = {r["daemon_seq"]: i for i, r in enumerate(rows)}
            def normalize(value):
                if isinstance(value, dict):
                    return {k: ranks.get(v, v) if k == "daemon_seq" else normalize(v)
                            for k, v in value.items()}
                if isinstance(value, list):
                    return [normalize(v) for v in value]
                return value
            state = replay._streams["fixture:replay"]
            seat = sessions.get("fixture:replay")
            # Fixture construction has independent transport/ownership IDs;
            # compare every intake-owned projection, not unrelated bootstrap IDs.
            fields = ("usage", "context_tokens", "context_level", "last_text", "last_kind",
                      "last_event_at", "last_activity", "routing_integrity", "capacity_retry")
            return normalize(rows), normalize(frames), {k: seat.get(k) for k in fields}, \
                (state.offset, state.session_id, state.provenance_state, state.cursor_norm_state,
                 replay.routing_integrity._claude_tuples)
        finally:
            close_pump(seed)
            if replay is not None:
                close_pump(replay)
            store.stop()
    assert asyncio.run(run(True)) == asyncio.run(run(False))


@pytest.mark.parametrize("stored", [0, 1, 3])
@pytest.mark.parametrize("changed", [False, True])
def test_partial_segments_and_changed_delivery_use_original_split(stored, changed):
    from ingest import _identity_key, append_ingested_event
    from test_native_input_lookup import seat, source, proof, put, TARGET, WIRE_A, WIRE_B

    async def run(baseline):
        store = Store(":memory:")
        store.start()
        if baseline:
            await drop_proof_index(store)
        frames = []
        event = source("operator\n" + WIRE_A + "\n" + WIRE_B)
        async def broadcast(frame):
            frames.append(frame)
        try:
            await store.submit(lambda c: (seat(c), c.execute(
                "UPDATE sessions SET pane_pid='4321'"), proof(c, WIRE_A, "a"),
                proof(c, WIRE_B, "b"), c.commit()))
            parts = await store.prepare_native_input_events([event])
            assert len(parts) >= 3
            await store.submit(lambda c: ([put(c, part) for part in parts[:stored]], c.commit()))
            if changed:
                # A new overlapping proof makes the original splitter flag
                # ambiguity even though retained cuts existed before the crash.
                await store.submit(lambda c: (proof(c, "operator\n" + WIRE_A, "changed"), c.commit()))
            lifecycle = await store.fetch_open_session_lifecycle(TARGET, pane_pid="4321")
            await append_ingested_event(store, broadcast, event, recent_limit=500, lifecycle=lifecycle)
            rows = await store.fetch_session_event_tail(TARGET, limit=500)
            return rows, frames
        finally:
            store.stop()
    assert asyncio.run(run(True)) == asyncio.run(run(False))


def test_plain_stored_input_becomes_ambiguous_after_delivery_change():
    from ingest import append_ingested_event
    from test_native_input_lookup import seat, source, proof, TARGET, WIRE_A
    async def run():
        store = Store(":memory:")
        store.start()
        event = source(WIRE_A + "\n" + WIRE_A)
        async def broadcast(frame):
            pass
        try:
            await store.submit(lambda c: (seat(c), c.execute("UPDATE sessions SET pane_pid='4321'"), c.commit()))
            lifecycle = await store.fetch_open_session_lifecycle(TARGET, pane_pid="4321")
            await append_ingested_event(store, broadcast, event, recent_limit=500, lifecycle=lifecycle)
            await store.submit(lambda c: (proof(c, WIRE_A, "new-proof"), c.commit()))
            prepared = await store.prepare_native_input_events([event])
            assert prepared[0]["raw"]["bug_ref"] == "ambiguous_delivery_span"
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("ingress", ["local", "push"])
@pytest.mark.parametrize("replay_wire", ["string", "non-string"])
def test_stored_tell_repairs_promotion_after_crash(monkeypatch, ingress, replay_wire):
    import comms as comms_module
    from codex_rollout_norm import normalize_codex_rollout_record
    from ingest import _identity_key
    from test_tell_late_proof_controls import setup
    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_POLL_S", 0.001)
    async def run():
        store, sessions, comms, tmux, request = await setup()
        try:
            request.update(from_stream_id="localhost:v2-sender", _auth_context={
                "stream_id": "localhost:v2-sender", "token_verified": True})
            await comms.tell(request)
            event = normalize_codex_rollout_record({"type": "response_item", "timestamp": STAMP,
                "payload": {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": tmux.pastes[0]}]}},
                host="localhost", session_name="v2-late-proof", session_id="native")[0]
            event["raw"]["jsonl_record_uuid"] = "stored-tell"
            # Simulate the exact crash boundary: row committed, reconciliation
            # did not execute. Restore the real method before replay.
            reconcile = store._reconcile_ingested_tell
            async def crash_gap(event):
                pass
            store._reconcile_ingested_tell = crash_gap
            seq = await store.append_session_event(request["stream_id"], event,
                                                    identity=_identity_key(event), limit=500)
            store._reconcile_ingested_tell = reconcile
            before = await store.get_tell_delivery(request["tell_id"])
            assert before["delivery"]["delivery_status"] == "committed_pending_proof"
            stored_rows = await store.fetch_session_event_tail(request["stream_id"], limit=500)
            await store.submit(lambda c: (c.execute("UPDATE sessions SET pane_pid='4321' "
                "WHERE host='localhost' AND session_name='v2-late-proof'"), c.commit()))
            lifecycle = await store.fetch_open_session_lifecycle(request["stream_id"], pane_pid="4321")
            frames = []
            append = await replay_through(ingress, store, lifecycle, frames)
            if replay_wire == "non-string":
                raw = {k: v for k, v in event["raw"].items() if k != "peer_wire_text"}
                event = {**event, "text": None, "raw": raw}
            assert await append(event) == 0
            after = await store.get_tell_delivery(request["tell_id"])
            assert after["delivery"]["delivery_status"] == "delivered"
            assert after["delivery"]["proof_event_id"] == seq
            assert await store.fetch_session_event_tail(request["stream_id"], limit=500) == stored_rows
            assert frames == []
        finally:
            store.stop()
    asyncio.run(run())


def test_first_replay_boundary_log_and_steady_state(tmp_path, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.ingest")
    async def run():
        path = tmp_path / "transcript.jsonl"
        items = records("claude", 2)
        write(path, items)
        boundary = path.stat().st_size
        with path.open("a") as f:
            f.write('{"partial":')
        store, sessions = await fixture(path, "claude")
        frames = []
        pump = pump_for(store, sessions, frames)
        try:
            await pump.run_pass()
            state = pump._streams["fixture:replay"]
            assert state.replay_complete and state.offset == boundary
            assert not pump._replay_backlog()
            calls = []
            store.call_diag.record = lambda name, *args: calls.append(name)
            # Replace the unfinished trailing line with a retained duplicate.
            write(path, items + [items[-1]])
            await drain(pump, path)
            assert not any("prepare_native_input_events" in name for name in calls)
            assert any("bind_send_occurrence" in name for name in calls)
            logs = [json.loads(r.message.split("ingest_replay_complete ", 1)[1])
                    for r in caplog.records if r.message.startswith("ingest_replay_complete ")]
            assert len(logs) == 1
            assert logs[0]["boundary"] == logs[0]["offset"] == boundary
            assert logs[0]["disposition"] == "consumed"
        finally:
            close_pump(pump)
            store.stop()
    asyncio.run(run())


def test_replay_completion_when_read_passes_captured_boundary(tmp_path, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.ingest")
    async def run():
        path = tmp_path / "growing.jsonl"
        items = records("claude", 3)
        write(path, items[:2])
        captured = path.stat().st_size
        store, sessions = await fixture(path, "claude")
        frames = []
        pump = pump_for(store, sessions, frames)
        pump.config.max_read_bytes = len((json.dumps(items[0]) + "\n").encode())
        try:
            await pump.run_pass()
            assert pump._streams["fixture:replay"].offset < captured
            write(path, items)
            pump.config.max_read_bytes = 4 * 1024 * 1024
            await pump.run_pass()
            state = pump._streams["fixture:replay"]
            assert state.replay_complete and state.offset == path.stat().st_size > captured
            logs = [json.loads(record.message.split("ingest_replay_complete ", 1)[1])
                    for record in caplog.records if record.message.startswith("ingest_replay_complete ")]
            assert len(logs) == 1
            assert logs[0]["boundary"] == captured < logs[0]["offset"]
            assert logs[0]["disposition"] == "consumed"
            assert len([frame for frame in frames if frame["type"] == "chat.event"]) == 3
        finally:
            close_pump(pump)
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("ingress", ["local", "push"])
@pytest.mark.parametrize("repair_from", ["user", "output"])
def test_stored_send_repairs_unbound_receipt_after_crash(tmp_path, ingress, repair_from):
    from ingest import _identity_key
    from test_send_semantics import FakeTmux, _new_comms, _open, HOST, NAME
    from v2_runtime import iso_now
    async def run():
        comms, store, sessions = _new_comms(FakeTmux(), tmp_path)
        target = f"{HOST}:{NAME}"
        try:
            await _open(comms, sessions)
            original = await comms.send({"stream_id": target, "text": "receipt crash gap",
                                         "request_id": "send-replay-crash"})
            event = {"kind": "USER", "stream_id": target, "provider": "claude",
                     "text": "receipt crash gap", "request_id": "send-replay-crash",
                     "timestamp": iso_now(), "raw": {"jsonl_record_uuid": "receipt-gap",
                                                      "jsonl_event_index": 0}}
            identity = _identity_key(event)
            event = await store.stamp_event_with_send_receipt(event)
            assert event["receipt_id"] == original["receipt_id"]
            reconcile = store._reconcile_ingested_tell
            async def crash_gap(event):
                pass
            store._reconcile_ingested_tell = crash_gap
            seq = await store.append_session_event(target, event, identity=identity, limit=500)
            if repair_from == "output":
                event = {**event, "kind": "ASSIST_TEXT", "raw": {"jsonl_record_uuid": "receipt-gap-output"}}
                event.pop("request_id")
                await store.append_session_event(target, event, identity=_identity_key(event), limit=500)
            store._reconcile_ingested_tell = reconcile
            await store.submit(lambda c: (c.execute("UPDATE sessions SET pane_pid='4321' "
                "WHERE host=? AND session_name=?", (HOST, NAME)), c.commit()))
            lifecycle = await store.fetch_open_session_lifecycle(target, pane_pid="4321")
            frames = []
            append = await replay_through(ingress, store, lifecycle, frames)
            assert await append(event) == 0
            rows = await store.submit(lambda c: [dict(row) for row in c.execute(
                "SELECT meta_json FROM v2_send_receipts WHERE to_stream_id=? "
                "AND request_id=? ORDER BY rowid", (target, "send-replay-crash"))])
            assert json.loads(rows[-1]["meta_json"])["_input_proof"]["proof_event_id"] == seq
            assert frames == []
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("mutation", ["generation", "rotate", "truncate"])
def test_recreated_or_replaced_transcript_matches_original(tmp_path, monkeypatch, mutation):
    import store as store_module
    monkeypatch.setattr(store_module.time, "time", lambda: 1790812800.0)
    monkeypatch.setattr(store_module, "iso_now", lambda: STAMP)
    async def run(baseline):
        path = tmp_path / "replace.jsonl"
        items = records("claude")
        write(path, items)
        store, sessions = await fixture(path, "claude")
        if baseline:
            await drop_proof_index(store)
        frames = []
        seed = pump_for(store, sessions, frames)
        replay = None
        try:
            await drain(seed, path)
            close_pump(seed)
            frames.clear()
            replay = pump_for(store, sessions, frames)
            replay.config.max_read_bytes = len((json.dumps(items[0]) + "\n").encode())
            await replay.run_pass()
            if mutation == "generation":
                await store.submit(lambda c: (c.execute("UPDATE sessions SET created_at=?",
                    ("2026-10-02T00:00:00Z",)), c.execute(
                    "UPDATE v2_session_generations SET generation='replacement'"), c.commit()))
                sessions._inv["fixture:replay"] = await store.fetch_session("fixture", "replay")
            else:
                replacement = records("claude", 1)
                replacement[0]["uuid"] = "replacement"
                replacement[0]["message"]["content"][0]["text"] = "new"
                if mutation == "rotate":
                    other = tmp_path / "incoming.jsonl"
                    write(other, replacement)
                    other.replace(path)
                else:
                    write(path, replacement)
            replay.config.max_read_bytes = 4 * 1024 * 1024
            await drain(replay, path)
            rows = await store.fetch_session_event_tail("fixture:replay", limit=500)
            ranks = {r["daemon_seq"]: i for i, r in enumerate(rows)}
            def normalized(values):
                return [{**v, "daemon_seq": ranks[v["daemon_seq"]]} for v in values]
            events = [f["event"] for f in frames if f["type"] == "chat.event"]
            return normalized(rows), normalized(events), sessions.get("fixture:replay").get("last_text")
        finally:
            close_pump(seed)
            if replay is not None:
                close_pump(replay)
            store.stop()
    assert asyncio.run(run(True)) == asyncio.run(run(False))
