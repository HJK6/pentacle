"""Unit tests for the ingest read/write path.

Covers the ingest pieces needed for a small, fast unit suite:
  * the store's `session_event_tail` append (insert + exactly-once dedup) and
    `fetch_session_event_tail` (newest-N, oldest-first, pre-existing rows);
  * the provider-jsonl normalizer's wire shapes;
  * the durable identity key's stability + dedup discrimination.
Each assertion covers a stable part of the public ingest contract.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace

import ingest as ingest_module
import pytest
import store as store_module

SERVICE_DIR = Path(__file__).resolve().parents[1]

from claude_jsonl_norm import normalize_claude_jsonl_records  # noqa: E402
from ingest import Ingest, _StreamIngest, _identity_key, _jsonl_event_identity  # noqa: E402
from inventory import InventoryEmitter  # noqa: E402
from sessions import Sessions  # noqa: E402
from main import assemble_sessions, attach_ingest_reactions
from store import Store  # noqa: E402


def _open_store() -> Store:
    store = Store(":memory:")
    store.start()
    return store


@pytest.mark.parametrize("cap", [1000, 1], ids=["all_ops", "one_op"])
@pytest.mark.parametrize("slow", [True, False], ids=["slow", "fast"])
def test_ingest_slow_pass_accounts_for_real_replay(tmp_path, monkeypatch, caplog, slow, cap):
    """Component evidence for the local ingest, writer and slow-pass log."""
    ticks = itertools.count()
    delay_s = 0

    def clock():
        return next(ticks) / 1000 + delay_s

    read_bound_span = ingest_module._read_bound_span

    def read_with_simulated_delay(path, *args):
        nonlocal delay_s
        if slow:
            delay_s += int(Path(path).stem[-1])
        return read_bound_span(path, *args)

    monkeypatch.setattr(ingest_module, "monotonic", clock)
    store_clock = SimpleNamespace(**vars(time))
    store_clock.monotonic = clock
    monkeypatch.setattr(store_module, "time", store_clock)
    monkeypatch.setattr(ingest_module, "_read_bound_span", read_with_simulated_delay)
    monkeypatch.setattr(ingest_module, "WRITER_OPS_LOGGED", cap, raising=False)
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.ingest")
    message = "private fixture message"
    transcript = (json.dumps({"type": "user", "uuid": "one", "sessionId": "native",
                              "message": {"role": "user", "content": message}}) + "\n").encode()

    async def go():
        store = _open_store()
        sessions = assemble_sessions(store, tmux=None, local_host="h")

        async def broadcast(_frame):
            pass

        pump = Ingest(store, sessions, None, broadcast, local_host="h", recent_limit=500)
        try:
            for index in range(1, 7):
                name = f"seat{index}"
                path = tmp_path / f"{name}.jsonl"
                path.write_bytes(transcript)
                await sessions.open("h", name, provider="claude", jsonl_path=str(path),
                                    pane_pid="4321", claude_session_id="native")
            assert await pump.run_pass() == 6
        finally:
            for state in pump._streams.values():
                ingest_module._close_stream(state)
            store.stop()

    asyncio.run(go())
    lines = [rec.getMessage() for rec in caplog.records
             if rec.getMessage().startswith("ingest_slow_pass ")]
    if not slow:
        assert lines == []
        return
    assert len(lines) == 1, lines
    (line,) = lines
    assert message not in line
    assert str(tmp_path) not in line
    metrics = json.loads(line.removeprefix("ingest_slow_pass "))
    assert metrics["seats"] == 6
    visits = metrics["slowest"]
    assert [visit["stream_id"] for visit in visits] == [f"h:seat{i}" for i in range(6, 1, -1)]
    for stats, seats in [(metrics["totals"], 6), *((visit, 1) for visit in visits)]:
        assert stats["replay_bytes"] == seats * len(transcript)
        assert stats["records_accepted"] == stats["events_appended"] == seats
        timed_fields = ("proof_ms", "store_queue_ms", "store_execution_ms",
                        "store_resume_ms", "residual_ms")
        assert stats["wall_ms"] == pytest.approx(sum(stats[field] for field in timed_fields), abs=0.005)
        assert stats["store_calls"] > 0
        for field in timed_fields[1:]:
            assert stats[field] > 0, field
    assert metrics["replay_bytes_by_seat"] == {f"h:seat{i}": len(transcript) for i in range(1, 7)}
    # Every writer callback in the pass, grouped by exact operation.
    ops = metrics["writer_ops"]
    names = [op["name"] for op in ops]
    if cap == 1:
        # The line names one operation; the total still covers every operation.
        assert len(ops) == 1
        assert metrics["writer_total"]["calls"] > ops[0]["calls"]
        assert metrics["writer_total"]["execution_ms"] > ops[0]["execution_ms"]
        assert abs(metrics["writer_total"]["calls"] - metrics["totals"]["store_calls"]) <= 1
        return
    assert len(names) == len(set(names))
    [append] = [op for op in ops if op["name"] == "Store.append_session_events_lifecycle_cas.locals._op"]
    assert append["calls"] > 0 and append["execution_ms"] > 0, names
    assert [op["execution_ms"] for op in ops] == sorted((op["execution_ms"] for op in ops), reverse=True)
    for key in ("calls", "queue_ms", "execution_ms"):
        assert metrics["writer_total"][key] == pytest.approx(sum(op[key] for op in ops), abs=0.01)
    # The worker records a call just after handing back its result, so one call
    # at each pass boundary may be counted in the neighbouring pass.
    assert abs(metrics["writer_total"]["calls"] - metrics["totals"]["store_calls"]) <= 1


def test_ingest_slow_pass_counts_segments_and_commits_before_publication_failure(tmp_path, monkeypatch, caplog):
    from test_native_input_lookup import WIRE_A, proof

    delay_s = 0
    monkeypatch.setattr(ingest_module, "monotonic", lambda: time.monotonic() + delay_s)
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.ingest")
    publications_failed = set()

    def claude_user(text):
        return {"type": "user", "uuid": "input", "sessionId": "native",
                "message": {"role": "user", "content": text}}

    codex = [{"type": "session_meta", "payload": {"id": "native"}}]
    for index in range(2):
        codex.append({"type": "response_item",
                      "payload": {"type": "message", "id": f"output-{index}", "role": "assistant",
                                  "content": [{"type": "output_text", "text": f"output {index}"}]}})
    transcripts = [
        ("segmented", "claude", [claude_user(f"before\n{WIRE_A}\nafter")]),
        ("claude-error", "claude", [claude_user("plain input")]),
        ("codex-error", "codex", codex),
    ]

    async def go():
        store = _open_store()
        sessions = assemble_sessions(store, tmux=None, local_host="h")

        async def broadcast(frame):
            nonlocal delay_s
            stream_id = frame["event"]["stream_id"]
            if stream_id != "h:segmented":
                delay_s += 6
                publications_failed.add(stream_id)
                raise OSError("fixture publication failure")

        pump = Ingest(store, sessions, None, broadcast, local_host="h", recent_limit=500)
        try:
            for name, provider, records in transcripts:
                path = tmp_path / f"{name}.jsonl"
                path.write_text("".join(json.dumps(record) + "\n" for record in records))
                row = await sessions.open("h", name, provider=provider, jsonl_path=str(path),
                                          pane_pid="4321", claude_session_id="native",
                                          session_generation="generation")
                if name == "segmented":
                    def seed(conn):
                        proof(conn, WIRE_A, "a", target=row["stream_id"], birth=row["created_at"])
                        conn.commit()
                    await store.submit(seed)
            assert await pump.run_pass() == 1
            durable = {}
            for name, _, _ in transcripts:
                stream_id = f"h:{name}"
                durable[stream_id] = len(await store.fetch_session_event_tail(stream_id, limit=500))
            return durable
        finally:
            for state in pump._streams.values():
                ingest_module._close_stream(state)
            store.stop()

    durable = asyncio.run(go())
    assert publications_failed == {"h:claude-error", "h:codex-error"}
    assert durable == {"h:segmented": 3, "h:claude-error": 1, "h:codex-error": 2}
    (line,) = [rec.getMessage() for rec in caplog.records
               if rec.getMessage().startswith("ingest_slow_pass ")]
    metrics = json.loads(line.removeprefix("ingest_slow_pass "))
    assert {visit["stream_id"]: visit["events_appended"] for visit in metrics["slowest"]} == durable
    assert metrics["totals"]["events_appended"] == sum(durable.values())


async def _count_user_and_tell(store: Store, stream_id: str) -> int:
    host, separator, session_name = stream_id.partition(":")
    assert separator and host and session_name
    row = await store.fetch_session(host, session_name)
    assert row is not None
    lifecycle = str(row["created_at"])
    return sum(
        [
            await store.count_session_events(
                stream_id, kind=kind, session_created_at=lifecycle,
            )
            for kind in ("USER", "TELL")
        ]
    )


def test_append_inserts_then_dedups_by_identity() -> None:
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "s", visibility="visible")
            ev = {"stream_id": "h:s", "provider": "claude", "kind": "USER",
                  "text": "hi", "timestamp": "2026-08-05T00:00:00Z",
                  "raw": {"jsonl_record_uuid": "u1", "jsonl_event_index": 0}}
            ident = _identity_key(ev)
            first = await store.append_session_event("h:s", ev, identity=ident, limit=500)
            second = await store.append_session_event("h:s", ev, identity=ident, limit=500)
            # Returns the durable event_id (daemon_seq) on insert, None on replay.
            assert isinstance(first, int) and first > 0, "first append must insert (return its event_id)"
            assert second is None, "same record must not re-insert (exactly-once)"
            rows = await store.fetch_session_event_tail("h:s", limit=500)
            assert len(rows) == 1, rows
        finally:
            store.stop()

    asyncio.run(_go())


def test_fetch_returns_newest_n_oldest_first() -> None:
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "s", visibility="visible")
            for i in range(5):
                ev = {"stream_id": "h:s", "provider": "claude", "kind": "USER",
                      "text": f"m{i}", "timestamp": f"2026-08-05T00:00:0{i}Z",
                      "raw": {"jsonl_record_uuid": f"u{i}", "jsonl_event_index": 0}}
                await store.append_session_event("h:s", ev, identity=_identity_key(ev), limit=500)
            rows = await store.fetch_session_event_tail("h:s", limit=3)
            assert [r["text"] for r in rows] == ["m2", "m3", "m4"], rows  # newest 3, oldest-first
        finally:
            store.stop()

    asyncio.run(_go())


def test_fetch_hides_a_preexisting_row_without_the_current_lifecycle() -> None:
    """P0: blank-lifecycle history cannot render into an unrelated live stream."""
    async def _go() -> None:
        store = _open_store()
        try:
            # No open_session: the stream is not live, exactly like a closed
            # previous lifecycle session whose only trace is its durable tail.
            ev = {"stream_id": "h:gone", "provider": "claude", "kind": "ASSIST_TEXT",
                  "text": "old", "timestamp": "2026-01-01T00:00:00Z",
                  "raw": {"jsonl_record_uuid": "old1", "jsonl_event_index": 0}}
            assert await store.append_session_event("h:gone", ev, identity=_identity_key(ev), limit=500)
            rows = await store.fetch_session_event_tail("h:gone", limit=500)
            assert rows == []
        finally:
            store.stop()

    asyncio.run(_go())


@pytest.mark.asyncio
async def test_raising_turn_hook_still_publishes_and_consumes_the_span(tmp_path, caplog):
    path = tmp_path / "native.jsonl"
    records = [
        {"type": "user", "message": {"content": "First"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Reply"}], "stop_reason": "end_turn"}},
        {"type": "user", "message": {"content": "Next"}},
    ]
    path.write_text("".join(json.dumps(dict(record, uuid=str(i), sessionId="native")) + "\n"
                            for i, record in enumerate(records)))
    observed, published = [], []

    def broken(row, position, event):
        observed.append(event["text"] if event is not None else "end_turn")
        raise RuntimeError("broken observer")

    async def broadcast(frame):
        published.append(frame["event"]["text"])

    store = _open_store()
    sessions = assemble_sessions(store, tmux=None, local_host="h")
    pump = Ingest(store, sessions, None, broadcast, local_host="h", recent_limit=64)
    pump.hooks.on_claude_turn = broken
    try:
        await sessions.open("h", "seat", provider="claude", jsonl_path=str(path),
                            pane_pid="4321", claude_session_id="native")
        assert await pump.run_pass() == 3
        assert observed == ["First", "end_turn", "Next"]
        assert published == ["First", "Reply", "Next"]
        assert pump._streams["h:seat"].offset == path.stat().st_size
        assert await pump.run_pass() == 0
        assert len([r for r in caplog.records if "turn hook failed sid=h:seat" in r.getMessage()]) == 1
    finally:
        for state in pump._streams.values():
            ingest_module._close_stream(state)
        store.stop()


def test_claude_groups_preserve_record_order_including_empty_and_multiblock():
    from claude_jsonl_norm import normalize_claude_jsonl_records_grouped

    records = [
        {"type": "user", "uuid": "u", "message": {"content": "first"}},
        {"type": "assistant", "uuid": "empty", "message": {"content": [], "stop_reason": "end_turn"}},
        {"type": "assistant", "uuid": "a", "message": {"content": [
            {"type": "text", "text": "second"}, {"type": "text", "text": "third"}]}},
    ]
    groups = normalize_claude_jsonl_records_grouped(records, host="h", session_name="seat")
    assert [[e["text"] for e in group] for group in groups] == [["first"], [], ["second", "third"]]


def test_normalizer_maps_user_and_assistant_records() -> None:
    records = [
        {"type": "user", "uuid": "u1", "sessionId": "sid",
         "message": {"content": "hello there"}},
        {"type": "assistant", "uuid": "a1", "sessionId": "sid",
         "message": {"content": [{"type": "text", "text": "hi back"}]}},
    ]
    events = normalize_claude_jsonl_records(records, host="h", session_name="s")
    kinds = [(e["kind"], e["text"]) for e in events]
    assert ("USER", "hello there") in kinds, kinds
    assert ("ASSIST_TEXT", "hi back") in kinds, kinds
    for e in events:  # wire shape: reader-facing keys are present
        for key in ("host", "provider", "stream_id", "kind", "text", "raw"):
            assert key in e, (key, e)


def test_synthetic_user_envelope_is_reclassified_system() -> None:
    records = [{"type": "user", "uuid": "u1", "sessionId": "sid",
                "message": {"content": "<system-reminder>noise</system-reminder>"}}]
    events = normalize_claude_jsonl_records(records, host="h", session_name="s")
    assert events and events[0]["kind"] == "SYSTEM", events


def test_identity_key_stable_and_discriminating() -> None:
    a = {"stream_id": "h:s", "provider": "claude", "kind": "USER", "text": "x",
         "raw": {"jsonl_record_uuid": "u1", "jsonl_event_index": 0}}
    b = {"stream_id": "h:s", "provider": "claude", "kind": "USER", "text": "x",
         "raw": {"jsonl_record_uuid": "u1", "jsonl_event_index": 1}}
    assert _identity_key(a) == _identity_key(dict(a))        # stable
    assert _identity_key(a) != _identity_key(b)              # index discriminates
    assert isinstance(_jsonl_event_identity(a), tuple)


def test_queued_wrapper_timestamp_and_identity_survive_replay(tmp_path):
    import json
    import copy
    from ingest import append_ingested_event
    from submission_events import submission_text_matches
    corpus = json.loads((SERVICE_DIR.parents[1] / 'pentacle-chat-core/tests/fixtures/provider-wrapper.json').read_text())
    queued = copy.deepcopy(corpus['queued_capture']['record'])
    records = [{'type': 'assistant', 'uuid': 'preceding-tool', 'timestamp': '2026-09-27T14:52:46.000Z',
        'message': {'content': [{'type': 'text', 'text': 'preceding output'}]}}, queued,
        corpus['image_meta_capture']]
    events = normalize_claude_jsonl_records(records, host='h', session_name='s')
    assert len(events) == 2
    event = events[1]
    assert event['timestamp'] == events[0]['timestamp']
    assert event['raw']['queued_at'] == queued['timestamp']
    assert event['kind'] == 'USER'
    assert event['text'] == corpus['queued_capture']['display_text']
    async def go():
        store = _open_store()
        broadcasts = []
        async def broadcast(frame):
            broadcasts.append(frame)
        try:
            await store.open_session('h', 's', provider='claude')
            ids = []
            for payload in events:
                ids.append(await append_ingested_event(store, broadcast, payload, recent_limit=500))
            broadcasts.clear()
            for _ in range(2):
                for payload in normalize_claude_jsonl_records(records, host='h', session_name='s'):
                    assert await append_ingested_event(store, broadcast, payload, recent_limit=500) is None
            assert broadcasts == []
            rows = await store.fetch_session_event_tail('h:s', limit=500)
            assert [e['daemon_seq'] for e in rows] == ids
            assert submission_text_matches(rows[1], corpus['queued_capture']['display_text'])
        finally:
            store.stop()
    asyncio.run(go())


def test_current_format_ingress_replay_keeps_legacy_identities(tmp_path):
    import json
    from ingest import append_ingested_event
    from submission_events import DurableUserEventProof, EventWatermark
    corpus = json.loads((SERVICE_DIR.parents[1] / 'pentacle-chat-core/tests/fixtures/provider-wrapper.json').read_text())
    capture = corpus['replay_capture']
    async def go():
        store = _open_store()
        broadcasts = []
        async def broadcast(frame):
            broadcasts.append(frame)
        try:
            session = await store.open_session('host', 'session', provider='claude')
            nid = 'notification-answer-notification-fixture'
            notice_body = corpus['queued_capture']['display_text']
            await store.enqueue_outbound_notice(notice_id=nid, kind='notification_answer',
                dedupe_key=nid, recipient_stream_id='host:session', tell_id=nid, body=notice_body,
                metadata={'notification_id': 'notification-fixture',
                    'producer_session_generation': session['session_generation']})
            await store.put_tell_delivery(nid, {'delivery': {'tell_id': nid,
                'to_stream_id': 'host:session', 'text': notice_body,
                'notification_answer_generation': session['session_generation'], 'attachments': []}})
            for event in capture['legacy_events']:
                assert await store.append_session_event('host:session', event,
                    identity=_identity_key(event), limit=500) is not None
            before = await store.fetch_session_event_tail('host:session', limit=500)
            identities = {e['raw']['jsonl_record_uuid']: (e['daemon_seq'], _identity_key(e)) for e in before}
            for _ in range(2):
                for event in normalize_claude_jsonl_records(capture['records'], host='host', session_name='session'):
                    assert await append_ingested_event(store, broadcast, event, recent_limit=500) is None
            after = await store.fetch_session_event_tail('host:session', limit=500)
            assert after == before
            assert broadcasts == []
            assert {e['raw']['jsonl_record_uuid']: (e['daemon_seq'], _identity_key(e)) for e in after} == identities
            assert all(e['kind'] == 'USER' for e in after)
            # The ordinary notice remains eligible for the real USER-only proof
            # even before the targeted queued-notice history correction.
            proof = await DurableUserEventProof(store, local_host='host').lookup('host:session',
                expected_text=corpus['queued_capture']['display_text'],
                watermark=EventWatermark('host:session', 0, 'reachable'))
            assert proof.proven
        finally:
            store.stop()
    asyncio.run(go())


# -- Codex rollout ingest ----------------------------------------------------
# These drive `_ingest_stream` directly with local synthetic records.

FIXTURES = SERVICE_DIR / "tests" / "fixtures"


class _StubSessions:
    """The two registry methods ingest actually calls."""

    @staticmethod
    def list_open() -> list[dict]:
        return []

    @staticmethod
    def split(stream_id: str) -> tuple[str, str]:
        host, name = stream_id.split(":", 1)
        return host, name

    @staticmethod
    def apply_durable(_stream_id: str, **_fields):
        return None

    @staticmethod
    def apply_genuine_activity_event(_stream_id: str, _event: dict, **_fields) -> None:
        return None


def _codex_ingest(store: Store, broadcast=None) -> "Ingest":
    return attach_ingest_reactions(Ingest(
        store, _StubSessions(), None, broadcast or (lambda _msg: asyncio.sleep(0)),
        local_host="h", recent_limit=500,
    ))



async def _codex_row(store: Store, path: Path, stream_id: str = "h:v2-codex", *, pane_pid: str = "8123") -> dict:
    # Ingest receives hydrated durable inventory rows in production. Bind the
    # test's transcript there too, preserving the real generation/source fence.
    host, name = stream_id.split(":", 1)
    row = await store.update_session(host, name, provider="codex", jsonl_path=str(path))
    return {**row, "pane_pid": pane_pid}


def test_codex_stream_ingests_events_instead_of_returning_zero() -> None:
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            st = _StreamIngest()
            path = FIXTURES / "codex_rollout_first_turn.jsonl"
            appended = await ingest._ingest_stream(await _codex_row(store, path), st, 500)
            assert appended > 0, "a Codex stream must no longer ingest zero events"
            assert await _count_user_and_tell(store, "h:v2-codex") == 3
        finally:
            store.stop()

    asyncio.run(_go())


def test_codex_terminal_error_is_persisted_broadcast_once_and_never_an_inbound_turn() -> None:
    async def _go() -> None:
        store = _open_store()
        broadcasts = []

        async def broadcast(frame):
            broadcasts.append(frame)

        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store, broadcast)
            row = await _codex_row(store, FIXTURES / "codex_terminal_error.jsonl")
            assert await ingest._ingest_stream(row, _StreamIngest(), 500) == 3
            assert await ingest._ingest_stream(row, _StreamIngest(), 500) == 0
            tail = await store.fetch_session_event_tail("h:v2-codex", limit=500)
            assert [e["kind"] for e in tail] == ["TOOL_USE", "TOOL_RESULT", "ERROR"]
            assert sum(f.get("event", {}).get("kind") == "ERROR" for f in broadcasts) == 1
            assert await _count_user_and_tell(store, "h:v2-codex") == 0
        finally:
            store.stop()

    asyncio.run(_go())


def test_ingest_advances_summary_only_from_persisted_turn_event() -> None:
    async def _go() -> tuple[float | None, str | None, list[dict]]:
        store = _open_store()
        broadcasts: list[dict] = []

        async def broadcast(frame: dict) -> None:
            broadcasts.append(frame)

        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123", created_at="2024-12-31T00:00:00Z")
            sessions = assemble_sessions(store, local_host="h")
            await sessions.refresh()
            ingest = Ingest(
                store,
                sessions,
                None,
                broadcast,
                local_host="h",
                recent_limit=500,
                inventory_emitter=InventoryEmitter(
                    sessions, broadcast, min_interval_s=0,
                ),
            )
            await ingest._ingest_stream(
                await _codex_row(store, FIXTURES / "codex_rollout_first_turn.jsonl"),
                _StreamIngest(),
                500,
            )
            row = sessions.get("h:v2-codex") or {}
            return (
                row.get("genuine_activity_at"),
                row.get("genuine_activity_generation"),
                broadcasts,
            )
        finally:
            store.stop()

    activity, generation, broadcasts = asyncio.run(_go())
    assert isinstance(activity, float)
    assert generation
    inventory = next(frame for frame in broadcasts if frame["type"] == "session.inventory")
    row = next(item for item in inventory["sessions"] if item["stream_id"] == "h:v2-codex")
    assert row["last_event_at"]


def test_codex_replay_from_start_appends_no_duplicates() -> None:
    """Exactly-once on Codex, the same floor the Claude path has: rediscovery
    replays from offset 0 and the durable identity must absorb it."""
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            path = FIXTURES / "codex_rollout_first_turn.jsonl"
            first = await ingest._ingest_stream(await _codex_row(store, path), _StreamIngest(), 500)
            replay = await ingest._ingest_stream(await _codex_row(store, path), _StreamIngest(), 500)
            assert first > 0 and replay == 0, (first, replay)
            assert await _count_user_and_tell(store, "h:v2-codex") == 3
        finally:
            store.stop()

    asyncio.run(_go())


def test_codex_foreign_transcript_is_rejected_not_silently_ingested() -> None:
    """The contamination guard reads `session_meta`; an alternate transcript
    format must not leave the identity check disarmed."""
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            st = _StreamIngest()
            st.session_id = "session-public-1"  # already bound
            foreign = FIXTURES / "codex_rollout_foreign_session.jsonl"
            row = await _codex_row(store, foreign)
            st.generation = row["session_generation"]
            appended = await ingest._ingest_stream(row, st, 500)
            assert appended == 0, "a foreign session's transcript must not be ingested"
            assert st.path == "", "the wrong binding must be dropped for re-discovery"
            assert await _count_user_and_tell(store, "h:v2-codex") == 0
        finally:
            store.stop()

    asyncio.run(_go())


def test_codex_first_bind_from_a_foreign_pane_is_rejected_before_broadcast() -> None:
    async def _go() -> None:
        store = _open_store()
        broadcasts: list[dict] = []

        async def broadcast(frame: dict) -> None:
            broadcasts.append(frame)

        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store, broadcast)
            foreign = FIXTURES / "codex_rollout_foreign_session.jsonl"
            appended = await ingest._ingest_stream(
                await _codex_row(store, foreign, pane_pid="7001"), _StreamIngest(), 500,
            )
            assert appended == 0
            assert broadcasts == []
            assert await store.fetch_session_event_tail("h:v2-codex", limit=500) == []
        finally:
            store.stop()

    asyncio.run(_go())


def test_codex_lifecycle_cas_loss_rejects_the_local_batch_without_broadcast() -> None:
    async def _go() -> None:
        store = _open_store()
        broadcasts: list[dict] = []

        async def broadcast(frame: dict) -> None:
            broadcasts.append(frame)

        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")

            async def cas_loss(_entries, *, limit, **_kwargs):
                return None

            store.append_session_events_lifecycle_cas = cas_loss  # type: ignore[method-assign]
            ingest = _codex_ingest(store, broadcast)
            appended = await ingest._ingest_stream(
                await _codex_row(store, FIXTURES / "codex_rollout_first_turn.jsonl"), _StreamIngest(), 500,
            )
            assert appended == 0
            assert broadcasts == []
            assert await store.fetch_session_event_tail("h:v2-codex", limit=500) == []
        finally:
            store.stop()

    asyncio.run(_go())


def test_codex_per_entry_drop_leaves_the_local_stream_unadvanced() -> None:
    """A local batch is one stream, so its per-entry drop is the whole verdict.

    The offset must stay put so the lines are re-read once a live pane rebinds
    the row, exactly as the pre-per-entry whole-batch rejection did.
    """
    async def _go() -> None:
        store = _open_store()
        broadcasts: list[dict] = []

        async def broadcast(frame: dict) -> None:
            broadcasts.append(frame)

        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            lifecycle = await store.fetch_open_session_lifecycle("h:v2-codex", pane_pid="8123")
            assert lifecycle is not None
            original_append = store.append_session_events_lifecycle_cas

            async def close_after_admission(entries, *, limit, **kwargs):
                assert await store.mark_closed(
                    "h", "v2-codex", closed_at="2026-09-02T12:00:00Z",
                    pane_status="pane_dead", expected_generation=lifecycle["generation"],
                ) is not None
                return await original_append(entries, limit=limit, **kwargs)

            store.append_session_events_lifecycle_cas = close_after_admission  # type: ignore[method-assign]
            ingest = _codex_ingest(store, broadcast)
            state = _StreamIngest()
            appended = await ingest._ingest_stream(
                await _codex_row(store, FIXTURES / "codex_rollout_first_turn.jsonl"), state, 500,
            )
            assert appended == 0
            assert state.offset == 0
            assert broadcasts == []
            assert await store.fetch_session_event_tail("h:v2-codex", limit=500) == []
        finally:
            store.stop()

    asyncio.run(_go())


def test_codex_storage_failure_rejects_the_local_batch_without_broadcast() -> None:
    async def _go() -> None:
        store = _open_store()
        broadcasts: list[dict] = []

        async def broadcast(frame: dict) -> None:
            broadcasts.append(frame)

        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")

            async def storage_failure(_entries, *, limit, **_kwargs):
                raise OSError("forced lifecycle-CAS storage failure")

            store.append_session_events_lifecycle_cas = storage_failure  # type: ignore[method-assign]
            ingest = _codex_ingest(store, broadcast)
            appended = await ingest._ingest_stream(
                await _codex_row(store, FIXTURES / "codex_rollout_first_turn.jsonl"), _StreamIngest(), 500,
            )
            assert appended == 0
            assert broadcasts == []
            assert await store.fetch_session_event_tail("h:v2-codex", limit=500) == []
        finally:
            store.stop()

    asyncio.run(_go())


def test_unknown_provider_still_short_circuits() -> None:
    """Only providers with a normalizer written for them are parsed."""
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-other", visibility="visible")
            ingest = _codex_ingest(store)
            row = {"stream_id": "h:v2-other", "provider": "mystery-agent",
                   "jsonl_path": str(FIXTURES / "codex_rollout_first_turn.jsonl")}
            assert await ingest._ingest_stream(row, _StreamIngest(), 500) == 0
        finally:
            store.stop()

    asyncio.run(_go())


async def _gemini_row(store: Store, path: Path, stream_id: str = "h:v2-gemini", *, pane_pid: str = "8123") -> dict:
    host, name = stream_id.split(":", 1)
    current = await store.fetch_session(host, name)
    row = await store.update_session(host, name, provider="gemini", jsonl_path=str(path),
        claude_session_id=current.get("claude_session_id") or "a1b2c3d4-1111-2222-3333-444455556666")
    return {**row, "pane_pid": pane_pid}


def test_gemini_native_recording_ingests_turns() -> None:
    """The always-on native chat recording is the gemini transcript source (the
    interactive pane cannot stream `-o stream-json`), so the pump must ingest
    its schema: metadata header, `$set` bumps, user/gemini turns with inline
    toolCalls, and error/info notices."""
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-gemini", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            st = _StreamIngest()
            path = FIXTURES / "gemini_native_recording.jsonl"
            appended = await ingest._ingest_stream(await _gemini_row(store, path), st, 500)
            # session_context SYSTEM + USER turn + (TOOL_USE + TOOL_RESULT +
            # ASSIST_TEXT from the tool turn) + closing ASSIST_TEXT + error
            # SYSTEM + info SYSTEM.
            assert appended == 8, appended
            rows = await store.fetch_session_event_tail("h:v2-gemini", limit=500)
            kinds = [r.get("kind") for r in rows]
            assert kinds.count("USER") == 1, kinds
            assert "Gemini session context established" in [r.get("text") for r in rows]
            assert "Two files: launch.py and ingest.py." in [r.get("text") for r in rows]
            tool_results = [r.get("text") for r in rows if r.get("kind") == "TOOL_RESULT"]
            assert tool_results == ["launch.py\ningest.py"], tool_results
            # Every durable event carries the recording's session identity.
            assert all(r.get("session_id") == "a1b2c3d4-1111-2222-3333-444455556666"
                       for r in rows), [r.get("session_id") for r in rows]
        finally:
            store.stop()

    asyncio.run(_go())


def test_gemini_replay_is_exactly_once() -> None:
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-gemini", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            st = _StreamIngest()
            path = FIXTURES / "gemini_native_recording.jsonl"
            row = await _gemini_row(store, path)
            assert await ingest._ingest_stream(row, st, 500) > 0
            assert await ingest._ingest_stream(row, st, 500) == 0
            rows = await store.fetch_session_event_tail("h:v2-gemini", limit=500)
            assert len(rows) == 8, len(rows)
        finally:
            store.stop()

    asyncio.run(_go())


def test_gemini_foreign_session_recording_is_never_ingested(tmp_path: Path) -> None:
    """The identity guard must reject a recording whose sessionId does not
    match the stream's bound identity."""
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-gemini", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            st = _StreamIngest()
            path = FIXTURES / "gemini_native_recording.jsonl"
            row = await _gemini_row(store, path)
            assert await ingest._ingest_stream(row, st, 500) > 0

            foreign = tmp_path / "foreign.jsonl"
            foreign.write_text(
                '{"sessionId":"ffff0000-1111-2222-3333-444455556666",'
                '"projectHash":"x","startTime":"2026-10-22T13:00:00.000Z",'
                '"lastUpdated":"2026-10-22T13:00:00.000Z","kind":"main"}\n'
                '{"id":"fu1","timestamp":"2026-10-22T13:00:01.000Z",'
                '"type":"user","content":[{"text":"another synthetic session"}]}\n'
            )
            rebound = await store.update_session("h", "v2-gemini", jsonl_path=str(foreign))
            row = {**rebound, "pane_pid": "8123"}
            appended = await ingest._ingest_stream(row, _StreamIngest(), 500)
            assert appended == 0, "a foreign recording must not append"
            rows = await store.fetch_session_event_tail("h:v2-gemini", limit=500)
            assert not any("another synthetic session" in str(r.get("text")) for r in rows)
        finally:
            store.stop()

    asyncio.run(_go())



def test_larger_replacement_file_does_not_ingest_a_foreign_session(tmp_path: Path) -> None:
    """Replacing a bound transcript with a larger file must not bypass the
    identity guard when the read begins in the middle of that file."""
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            st = _StreamIngest()
            bound = tmp_path / "rollout.jsonl"
            bound.write_bytes((FIXTURES / "codex_rollout_first_turn.jsonl").read_bytes())

            first = await ingest._ingest_stream(await _codex_row(store, bound), st, 500)
            assert first > 0 and st.offset > 0

            # Replace in place with a different session's transcript, padded so
            # the new file is strictly larger than the consumed offset.
            foreign = (FIXTURES / "codex_rollout_foreign_session.jsonl").read_text()
            padding = "".join(
                '{"timestamp":"2026-08-08T19:22:0%d.000Z","type":"event_msg",'
                '"payload":{"type":"token_count"},"ordinal":%d}\n' % (i % 10, 100 + i)
                for i in range(200)
            )
            bound.unlink()
            bound.write_text(foreign + padding)
            assert bound.stat().st_size > st.offset, "the probe requires a LARGER replacement"

            appended = await ingest._ingest_stream(await _codex_row(store, bound), st, 500)
            assert appended == 0, "a replaced transcript must not be ingested blind"
            assert st.path == "", "the stale binding must be dropped"
            assert st.session_id, "the bound identity is KEPT so the re-bind must match it"

            rows = await store.fetch_session_event_tail("h:v2-codex", limit=500)
            texts = [r.get("text") or "" for r in rows]
            assert not any("another synthetic session" in t for t in texts), texts
        finally:
            store.stop()

    asyncio.run(_go())


def test_same_inode_in_place_replacement_is_rejected(tmp_path: Path) -> None:
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            st = _StreamIngest()
            bound = tmp_path / "rollout.jsonl"
            bound.write_bytes((FIXTURES / "codex_rollout_first_turn.jsonl").read_bytes())
            first = await ingest._ingest_stream(await _codex_row(store, bound), st, 500)
            assert first > 0 and st.offset > 0

            foreign = (FIXTURES / "codex_rollout_foreign_session.jsonl").read_text()
            bound.write_text(foreign + (" " * 2400))
            appended = await ingest._ingest_stream(await _codex_row(store, bound), st, 500)
            assert appended == 0
            assert st.path == ""
            assert await store.fetch_session_event_tail("h:v2-codex", limit=500)
        finally:
            store.stop()

    asyncio.run(_go())


def test_replacement_between_bind_and_read_is_rejected(tmp_path: Path, monkeypatch) -> None:
    async def _go() -> None:
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            ingest = _codex_ingest(store)
            st = _StreamIngest()
            bound = tmp_path / "rollout.jsonl"
            bound.write_bytes((FIXTURES / "codex_rollout_first_turn.jsonl").read_bytes())
            first = await ingest._ingest_stream(await _codex_row(store, bound), st, 500)
            assert first > 0 and st.offset > 0

            foreign = (FIXTURES / "codex_rollout_foreign_session.jsonl").read_text()
            bound.write_bytes(bound.read_bytes() + b" \n")
            original_read = ingest_module._read_bound_span

            def replace_before_read(path, fd, start, end):
                bound.unlink()
                bound.write_text(foreign + (" " * 2400))
                return original_read(path, fd, start, end)

            monkeypatch.setattr(ingest_module, "_read_bound_span", replace_before_read)
            appended = await ingest._ingest_stream(await _codex_row(store, bound), st, 500)
            assert appended == 0
            assert st.path == ""
            assert await store.fetch_session_event_tail("h:v2-codex", limit=500)
        finally:
            store.stop()

    asyncio.run(_go())


def test_gemini_first_recording_must_match_launch_identity(tmp_path):
    """A first-read foreign header must not become authority after restart."""
    async def run():
        store = _open_store()
        try:
            await store.open_session("h", "v2-gemini", visibility="visible", pane_pid="8123",
                                     claude_session_id="expected-native-id")
            row = await _gemini_row(store, FIXTURES / "gemini_native_recording.jsonl")
            assert await _codex_ingest(store)._ingest_stream(row, _StreamIngest(), 500) == 0
            assert await store.fetch_session_event_tail("h:v2-gemini", limit=50) == []
        finally:
            store.stop()
    asyncio.run(run())


def test_gemini_native_updates_replay_exactly_once_in_durable_store():
    """Shapes derived from Gemini CLI v0.65.0 chatRecordingService/Types."""
    async def run():
        store = _open_store()
        try:
            await store.open_session("h", "v2-gemini", visibility="visible", pane_pid="8123")
            row = await _gemini_row(store, FIXTURES / "gemini_native_updates.jsonl")
            ingest = _codex_ingest(store)
            assert await ingest._ingest_stream(row, _StreamIngest(), 500) == 3
            assert await ingest._ingest_stream(row, _StreamIngest(), 500) == 0
            rows = await store.fetch_session_event_tail("h:v2-gemini", limit=50)
            assert [e["kind"] for e in rows] == ["TOOL_USE", "ASSIST_TEXT", "TOOL_RESULT"]
            assert rows[-1]["text"] == "ok"
        finally:
            store.stop()
    asyncio.run(run())
