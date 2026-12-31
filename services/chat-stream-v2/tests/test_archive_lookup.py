"""Live ingest, with receipt reconciliation enabled, across retention and outages."""
import asyncio
import hashlib
import json
import sqlite3
import time
from contextlib import closing

import pytest

from main import assemble_retention
from retention import ARCHIVE_IDENTITY_INDEX, RetentionError
from store import Store
from test_send_receipt_late_proof import BIRTH, BODY, CLAIM, EVENT_TIME, GENERATION, TARGET
from mirror_fixtures import _file_db_dir  # noqa: F401
from test_resume_no_transcript_replay import (SEAT, _archive_of, _close, _close_and_archive, _read, _run, _said,
                                              _seat, _without)
from test_retention import cfg


def test_rereading_between_two_batches_does_not_hinder_retention(caplog):
    """A lookup must leave no lock on the archive: retention commits to it next."""
    async def body(store):
        old = _said(*(f"m-{i}" for i in range(60)))
        await _read(store, await _seat(store, 1), old)
        await _close_and_archive(store, SEAT)
        second = await _seat(store, 2)
        other = "fixture-root:other"
        await _read(store, await _seat(store, 1, "other"), _said(*(f"o-{i}" for i in range(8)), stream_id=other))
        await _close(store, other)

        job = assemble_retention(store, cfg(batch_size=1, tail_keep=1000))
        submit, replayed = job._submit, []

        async def then_reread(fn):
            result = await submit(fn)
            if old:
                replayed.extend(await _read(store, second, [old.pop()]))
            return result

        job._submit = then_reread
        result = await job.run_pass()
        assert (result.sessions_moved, result.events_moved) == (1, 8)
        with closing(sqlite3.connect(_archive_of(store))) as db:
            assert db.execute("SELECT COUNT(*) FROM session_event_tail WHERE stream_id=?",
                              (other,)).fetchone()[0] == 8
        assert "identity index not built" not in caplog.text
        assert len(replayed) > 8 and set(replayed) == {None}

    _run(body)


@pytest.mark.parametrize("outage", ["missing", "foreign"])
def test_an_unusable_archive_costs_one_log_line_and_no_record(caplog, outage):
    async def body(store):
        old = _said("m-1", "m-2")
        assert all(await _read(store, await _seat(store, 1), old))
        await _close_and_archive(store, SEAT)
        second = await _seat(store, 2)
        repair = _without(_archive_of(store), outage)

        # The history repeats, as it did before the archive was looked at.
        assert all(await _read(store, second, [old[0], *_said("m-3")]))
        assert all(await _read(store, second, _said("m-4")))
        stored = await store.submit(lambda conn: [json.loads(row[0])["text"] for row in conn.execute(
            "SELECT event_json FROM session_event_tail WHERE stream_id=? ORDER BY event_id", (SEAT,))])
        assert stored == ["text of m-1", "text of m-3", "text of m-4"]
        lines = [entry for entry in caplog.records if "archived events unavailable" in entry.getMessage()]
        assert len(lines) == 1, "one line per outage, not per record or batch"

        repair()
        assert await _read(store, second, [old[1]]) == [None], "the outage must not be remembered"

    _run(body)


@pytest.mark.parametrize("kind", ["USER", "TELL"])
@pytest.mark.parametrize("outage", ["missing", "foreign"])
def test_native_input_still_requires_archive_history(kind, outage):
    async def body(store):
        await _read(store, await _seat(store, 1), _said("old"))
        await _close_and_archive(store, SEAT)
        second = await _seat(store, 2)
        repair = _without(_archive_of(store), outage)
        event = dict(_said("input")[0], kind=kind)
        try:
            with pytest.raises(RetentionError):
                await _read(store, second, [event])
        finally:
            repair()
        assert await _read(store, second, [event]) == [None]

    _run(body)


@pytest.mark.parametrize("recovery", ["USER", "ASSIST_TEXT"])
def test_assistant_echo_preserves_pending_proof_until_replay(tmp_path, recovery):
    """A real pending receipt, a failed post-commit lookup and one eventual settlement."""
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            await store.open_session(*TARGET.split(":"), created_at=BIRTH, session_generation=GENERATION)
            await assemble_retention(store, cfg()).run_pass()
            ids = dict(request_id="send-native", receipt_id="receipt-native")
            proof = dict(to_stream_id=TARGET, proof_session_created_at=BIRTH, proof_generation=GENERATION,
                         proof_watermark=0, proof_watermark_state="reachable", wire_text=BODY,
                         wire_length=len(BODY), wire_sha256=hashlib.sha256(BODY.encode()).hexdigest())
            await store.append_send_receipt(
                **ids, to_stream_id=TARGET, state="accepted", wire_text=BODY, display_text=BODY,
                attachments=[], delivery="committed_pending_proof", submission_confirmed=False,
                attempts=1, created_at=CLAIM, meta_json=json.dumps({"_input_proof": proof}))

            async def receipts():
                return await store.submit(lambda c: [tuple(row) for row in c.execute(
                    "SELECT delivery,meta_json FROM v2_send_receipts WHERE request_id=? ORDER BY rowid",
                    (ids["request_id"],))])

            async def append(kind, identity):
                event = dict(**ids, kind=kind, stream_id=TARGET, provider="claude", text=BODY,
                             timestamp=EVENT_TIME, raw={"message_id": identity})
                return await store.append_session_event(TARGET, event, identity=identity, limit=100)

            before = await receipts()
            assert [state for state, _ in before] == ["committed_pending_proof"]
            restore = _without(_archive_of(store), "missing")
            try:
                assert await append("ASSIST_TEXT", "quote")
                with pytest.raises(RetentionError):
                    await append("USER", "native")
                assert await append("ASSIST_TEXT", "another-quote")
                assert await receipts() == before
            finally:
                restore()
            native_id = await store.submit(lambda c: c.execute(
                "SELECT event_id FROM session_event_tail WHERE identity='native'").fetchone()[0])
            for _ in range(2):
                # A replay of either record can find the original USER proof.
                assert await append(recovery, "native" if recovery == "USER" else "another-quote") is None
                rows = await receipts()
                assert [state for state, _ in rows] == ["committed_pending_proof", "landed"]
                assert json.loads(rows[-1][1])["_input_proof"]["proof_event_id"] == native_id
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["ASSIST_TEXT", "TOOL_RESULT", "SYSTEM", "USER", "TELL"])
def test_local_ingest_outage_and_recovery(kind, caplog):
    from ingest import append_ingested_event

    async def body(store):
        seen = []

        async def broadcast(frame):
            seen.append(frame["event"]["daemon_seq"])

        await _read(store, await _seat(store, 1), _said("old"))
        await _close_and_archive(store, SEAT)
        second = await _seat(store, 2)
        event = dict(_said("private-fixture-body")[0], kind=kind)
        if kind == "TELL":
            event["raw"]["tell_id"] = "peer-message"

        async def ingest():
            return await append_ingested_event(store, broadcast, event, recent_limit=100, lifecycle=second)

        async def count():
            return await store.submit(lambda c: c.execute(
                "SELECT COUNT(*) FROM session_event_tail WHERE stream_id=?", (SEAT,)).fetchone()[0])

        native = kind in ("USER", "TELL")
        restore = _without(_archive_of(store), "missing")
        try:
            if native:
                with pytest.raises(RetentionError):
                    await ingest()
                assert await count() == 0 and not seen
            else:
                seq = await ingest()
                assert seq and seen == [seq]
                assert await count() == 1
            assert not _archive_of(store).exists()
            assert not await store.submit(lambda c: c.in_transaction)
        finally:
            restore()
        if native:
            assert await ingest()
        assert await ingest() is None
        assert len(seen) == await count() == 1
        assert "private-fixture-body" not in caplog.text

    _run(body)


@pytest.mark.parametrize("mixed", [False, True])
def test_remote_batch_retries_native_input_as_a_unit(mixed):
    from test_event_push import _ev, _push, _sink

    async def body(store):
        host, session = "archive-peer", "v2-abc"
        stream_id = f"{host}:{session}"
        await store.open_session(host, session, visibility="visible", provider="claude", pane_pid="4271")
        await assemble_retention(store, cfg()).run_pass()
        ep, frames, _ = _sink(store)
        kinds = ["ASSIST_TEXT", "USER" if mixed else "ASSIST_TEXT", "ASSIST_TEXT"]
        batch = [dict(_ev(f"id-{i}", f"fixture {i}", stream_id=stream_id), kind=kind) for i, kind in enumerate(kinds)]

        async def push():
            return await ep.handle_push(_push(ep, batch, host=host))

        restore = _without(_archive_of(store), "missing")
        try:
            first = await push()
            if mixed:
                assert first["error"] == "ingest_failed"
                assert not frames and not await store.fetch_session_event_tail(stream_id, limit=100)
            else:
                assert first["type"] == "event.push.ok", first
                assert first["inserted"] == len(batch)
        finally:
            restore()
        assert (await push())["inserted"] == (len(batch) if mixed else 0)
        assert (await push())["inserted"] == 0
        assert [f["event"]["kind"] for f in frames if f["type"] == "chat.event"] == kinds

    _run(body)


def test_local_codex_batch_delivers_while_archive_unavailable(tmp_path):
    from ingest import _StreamIngest
    from test_ingest import _codex_ingest, _codex_row

    async def body(store):
        seen = []

        async def broadcast(frame):
            seen.append(frame["event"]["text"])

        path = tmp_path / "chat.jsonl"
        records = [{"type": "session_meta", "payload": {"id": "native"}}]
        for i in range(2):
            records.append({"type": "response_item",
                            "payload": {"type": "message", "id": f"output-{i}", "role": "assistant",
                                        "content": [{"type": "output_text", "text": f"output {i}"}]}})
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
        row = await _codex_row(store, path)
        await assemble_retention(store, cfg()).run_pass()
        pump = _codex_ingest(store, broadcast)
        restore = _without(_archive_of(store), "foreign")
        try:
            assert await pump._ingest_stream(row, _StreamIngest(), 500) == 2
        finally:
            restore()
        assert await pump._ingest_stream(row, _StreamIngest(), 500) == 0
        assert seen == ["output 0", "output 1"]

    _run(body)


def test_a_fixed_last_line_is_delivered_while_archive_unavailable(tmp_path):
    from ingest import _StreamIngest
    from test_ingest import _codex_ingest, _codex_row

    async def body(store):
        seen = []

        async def broadcast(frame):
            seen.append(frame["event"]["text"])

        path = tmp_path / "chat.jsonl"
        records = [{"type": "session_meta", "payload": {"id": "native"}}]
        for i, text in enumerate(("output 0", "Nothing new.")):
            records.append({"type": "response_item",
                            "payload": {"type": "message", "id": f"output-{i}", "role": "assistant",
                                        "phase": "final_answer",
                                        "content": [{"type": "output_text", "text": text}]}})
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
        row = await _codex_row(store, path)
        await assemble_retention(store, cfg()).run_pass()
        pump = _codex_ingest(store, broadcast)
        restore = _without(_archive_of(store), "foreign")
        try:
            assert await pump._ingest_stream(row, _StreamIngest(), 500) == 2
        finally:
            restore()
        assert await pump._ingest_stream(row, _StreamIngest(), 500) == 0
        assert seen == ["output 0", "Nothing new."]

    _run(body)


@pytest.mark.parametrize("attached", [False, True])
def test_locked_archive_does_not_hold_writer_or_disable_receipt_lookup(caplog, attached):
    """Even a previously attached reader must respect the short archive timeout."""
    async def body(store):
        lifecycle = await _seat(store, 1)
        await _read(store, lifecycle, _said("warm"))
        if not attached:
            await assemble_retention(store, cfg()).run_pass()
        assert await store.submit(lambda c: c.history_attachment_identity is not None) is attached
        archive = _archive_of(store)
        timeout = await store.submit(lambda c: c.execute("PRAGMA busy_timeout").fetchone()[0])
        with closing(sqlite3.connect(archive)) as db:
            db.execute("BEGIN EXCLUSIVE")
            start = time.monotonic()
            assert all(await _read(store, lifecycle, _said(*(f"reply-{i}" for i in range(24)))))
            assert time.monotonic() - start < 2
            assert not await store.submit(lambda c: c.in_transaction)
            assert await store.submit(lambda c: c.execute("PRAGMA busy_timeout").fetchone()[0]) == timeout
        assert all(await _read(store, lifecycle, _said("after")))
        assert caplog.text.count("archived events unavailable") == 1

    _run(body)


def test_archive_error_stepping_proof_rows_does_not_hide_a_hot_write_failure(monkeypatch):
    import tell_proof

    async def body(store):
        seat = await _seat(store, 1)
        await _read(store, seat, _said("warm"))

        class BrokenCursor:
            def __init__(self, conn):
                self.conn = conn

            def fetchall(self):
                self.conn.execute("BEGIN")
                raise sqlite3.OperationalError("database is locked")

        with monkeypatch.context() as probe:
            probe.setattr(tell_proof, "history_query", lambda c, *a, **kw: BrokenCursor(c))
            assert all(await _read(store, seat, _said("still-live")))
            assert not await store.submit(lambda c: c.in_transaction)
            with pytest.raises(RetentionError):
                await _read(store, seat, [dict(_said("user")[0], kind="USER")])
            assert not await store.submit(lambda c: c.in_transaction)
        await store.submit(lambda c: c.execute(
            "CREATE TEMP TRIGGER failed_write BEFORE INSERT ON session_event_tail "
            "BEGIN SELECT RAISE(ABORT, 'write refused'); END"))
        with pytest.raises(sqlite3.IntegrityError, match="write refused"):
            await _read(store, seat, _said("write-error"))
        assert not await store.submit(lambda c: c.in_transaction)

    _run(body)


@pytest.mark.parametrize("outage", ["missing", "foreign"])
def test_tell_outage_retains_pending_receipt_until_one_live_delivery(tmp_path, monkeypatch, outage):
    import comms
    from codex_rollout_norm import normalize_codex_rollout_record
    from ingest import append_ingested_event
    from test_tell_late_proof_controls import setup

    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_POLL_S", 0.001)

    async def run():
        store, _, sender, pane, request = await setup(tmp_path / "sessions.db")
        frames = []

        async def broadcast(frame):
            frames.append(frame["event"]["daemon_seq"])

        try:
            await assemble_retention(store, cfg()).run_pass()
            peer = "localhost:v2-sender"
            request.update(from_stream_id=peer, _auth_context={"stream_id": peer, "token_verified": True})
            assert (await sender.tell(request))["delivery_status"] == "committed_pending_proof"
            pending = await store.get_tell_delivery(request["tell_id"])
            event, = normalize_codex_rollout_record({
                "type": "response_item", "timestamp": "2026-10-31T22:00:00Z",
                "payload": {"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": pane.pastes[0]}]},
            }, host="localhost", session_name="v2-late-proof", session_id="native-session")
            assert event["kind"] == "TELL"
            restore = _without(_archive_of(store), outage)
            try:
                with pytest.raises(RetentionError):
                    await append_ingested_event(store, broadcast, event, recent_limit=100)
                assert not frames
                assert await store.get_tell_delivery(request["tell_id"]) == pending
            finally:
                restore()
            seq = await append_ingested_event(store, broadcast, event, recent_limit=100)
            assert seq and await append_ingested_event(store, broadcast, event, recent_limit=100) is None
            final = await store.get_tell_delivery(request["tell_id"])
            assert final["reply"]["delivery_status"] == "delivered"
            assert final["reply"]["proof_event_id"] == seq
            assert final["ledger_row_id"] == pending["ledger_row_id"]
            assert frames == [seq] and len(pane.pastes) == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_interleaved_proof_read_allows_identity_index_rebuild():
    async def body(store):
        await _read(store, await _seat(store, 1), _said("old"))
        await _close_and_archive(store, SEAT)
        second = await _seat(store, 2)
        _without(_archive_of(store), "unindexed")
        # Losing the optional replay index leaves receipt history usable.
        assert all(await _read(store, second, [dict(_said("user")[0], kind="USER")]))
        job = assemble_retention(store, cfg(batch_size=1))
        submit = job._submit

        async def interleave(fn):
            result = await submit(fn)
            await store._reconcile_ingested_tell(_said("follow-on")[0])
            return result

        job._submit = interleave
        await job.run_pass()
        with closing(sqlite3.connect(_archive_of(store))) as db:
            assert db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                              (ARCHIVE_IDENTITY_INDEX,)).fetchone()
        assert await _read(store, second, _said("old")) == [None]

    _run(body)


@pytest.mark.parametrize("outage,verified", [
    ("healthy", True), ("missing", True), ("foreign", True), ("locked", True), ("missing", False),
])
def test_operator_answer_after_peer_tell_is_mirrored_once(monkeypatch, tmp_path, outage, verified):
    import comms
    from assistant_composite import AssistantComposite
    from codex_rollout_norm import normalize_codex_rollout_record
    from ingest import append_ingested_event
    from test_assistant_prose_mirror import ASSISTANT, _answer_rows, _config_for, _route_for
    from test_tell_late_proof_controls import setup

    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_POLL_S", 0.001)

    async def run():
        store, _, sender, pane, request = await setup(tmp_path / "sessions.db")
        target = request["stream_id"]
        host, name = target.split(":")
        composite = None
        frames = []

        async def dispatch(route):
            return {"delivery": "landed"}

        async def broadcast(frame):
            frames.append(frame["event"])

        def message(identity, text, role="user"):
            item = {"type": "message", "id": identity, "role": role,
                    "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}]}
            if role == "assistant":
                item["phase"] = "final_answer"
            event, = normalize_codex_rollout_record(
                {"type": "response_item", "timestamp": "2026-10-31T22:00:00Z", "payload": item},
                host=host, session_name=name, session_id="turn-session")
            return event

        try:
            await store.update_session(host, name, pane_pid="4242")
            life = await store.fetch_open_session_lifecycle(target, pane_pid="4242")
            composite = AssistantComposite(store, config=_config_for(target, life["generation"]), dispatch=dispatch)
            await composite.ensure_projection()
            await assemble_retention(store, cfg()).run_pass()
            route = await _route_for(composite, store, "question")
            wire = json.loads(route["route_json"])["direct_envelope"]["wire_body"]

            async def ingest(event):
                return await append_ingested_event(store, broadcast, event, recent_limit=100, lifecycle=life)

            assert await ingest(message("operator", wire))
            peer = "localhost:v2-sender"
            request.update(from_stream_id=peer, _auth_context={"stream_id": peer, "token_verified": True,
                                                             "session_generation": "peer-generation"})
            assert (await sender.tell(request))["delivery_status"] == "committed_pending_proof"
            tell = message("peer", pane.pastes[0])
            assert tell["kind"] == "TELL"
            tell_seq = await ingest(tell)
            proof = await store.get_tell_delivery(request["tell_id"])
            assert proof["reply"]["proof_event_id"] == tell_seq
            if not verified:
                assert await ingest(message("unknown", "Unverified follow-up"))
            frames.clear()
            answer = message("answer", "Answer to operator", "assistant")
            if outage == "locked":
                lock = sqlite3.connect(_archive_of(store))
                lock.execute("BEGIN EXCLUSIVE")
                restore = lock.close
            elif outage == "healthy":
                restore = lambda: None
            else:
                restore = _without(_archive_of(store), outage)
            try:
                began = time.monotonic()
                seq = await ingest(answer)
                assert time.monotonic() - began < 1
                assert seq and not await store.submit(lambda c: c.in_transaction)
                assert [e["stream_id"] for e in frames].count(target) == 1
                copy = await store.assistant_mirror_event_for_source(seq)
                if verified:
                    assert copy and copy["stream_id"] == ASSISTANT
                    assert copy["reply_to_message_id"] == "question"
                    assert copy["text"] == "Answer to operator"
                else:
                    assert copy is None
            finally:
                restore()
            assert await ingest(answer) is None
            mirrored = await _answer_rows(store)
            assert [e["daemon_seq"] for e in mirrored] == ([copy["daemon_seq"]] if verified else [])
            if verified:
                assert mirrored[0]["raw"]["mirrored_from"]["event_id"] == seq
            assert await store.get_tell_delivery(request["tell_id"]) == proof
            assert len(pane.pastes) == 1
        finally:
            if composite is not None:
                await composite.stop()
            store.stop()

    asyncio.run(run())


def test_turn_origin_needs_the_exact_send_anchor_during_outage(tmp_path):
    from tell_proof import input_origin, turn_input_origin

    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            await store.open_session(*TARGET.split(":"), created_at=BIRTH, session_generation=GENERATION)
            await assemble_retention(store, cfg()).run_pass()
            event = dict(kind="USER", stream_id=TARGET, provider="claude", text=BODY, timestamp=EVENT_TIME)
            seq = await store.append_session_event(TARGET, event, identity="input", limit=100)
            proof = dict(to_stream_id=TARGET, proof_session_created_at=BIRTH, proof_generation=GENERATION,
                         proof_watermark=0, proof_watermark_state="reachable", wire_text=BODY,
                         wire_length=len(BODY), wire_sha256=hashlib.sha256(BODY.encode()).hexdigest(),
                         sender_kind="service", sender_verified=True)
            for bound in (False, True):
                if bound:
                    proof["proof_event_id"] = seq
                await store.append_send_receipt(
                    request_id="send", receipt_id="receipt", to_stream_id=TARGET, state="accepted",
                    wire_text=BODY, display_text=BODY, attachments=[], delivery="committed_pending_proof",
                    submission_confirmed=False, attempts=1, created_at=CLAIM,
                    meta_json=json.dumps({"_input_proof": proof}))
                restore = _without(_archive_of(store), "missing")
                try:
                    with pytest.raises(RetentionError):
                        await store.submit(lambda c: input_origin(c, event, seq))
                    origin = await store.submit(lambda c: turn_input_origin(c, event, seq))
                    assert origin["kind"] == ("service" if bound else "unknown")
                    assert origin["verified"] is bound
                    other = await store.submit(lambda c: turn_input_origin(c, event, seq + 1))
                    assert not other["verified"]
                finally:
                    restore()
        finally:
            store.stop()

    asyncio.run(run())
