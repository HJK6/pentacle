"""Physical send identity, replay correlation and retained USER ownership."""

import asyncio
from datetime import datetime, timedelta, timezone
import json

import pytest

from ingest import _identity_key, append_ingested_event
from store import Store, _insert_send_receipt_row, _send_wire_digest, _sweep_unproven_sends_conn
from test_send_idempotency_dedupe import AUTH, HOST, NAME, STREAM, VALID, FakeTmux, _new_comms, _open
from v2_runtime import iso_now


def _message(request, *, optimistic="optimistic-one", actor="operator:op-1", text="same caption", duration=1):
    return dict(stream_id=STREAM, request_id=request, text=text, optimistic_id=optimistic,
                _auth_context={**AUTH, "operator_principal": actor}, meta={"voice": {"duration_s": duration}})


async def _history(store, request):
    return await store.submit(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_send_receipts WHERE request_id=? ORDER BY rowid", (request,))])


def _user(text, **identity):
    return dict(kind="USER", stream_id=STREAM, provider="claude", text=text, timestamp=iso_now(),
                raw={"jsonl_record_uuid": "original-user", "jsonl_event_index": 0}, **identity)


@pytest.mark.parametrize("actor", ["operator:op-1", "operator:op-2"])
def test_exact_alias_replay_cannot_relabel_user_proof(tmp_path, actor):
    """Case 12: fourth review's foreign-actor replay, with the actual ingest stamp."""
    async def run():
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)
        events = []

        async def record(frame):
            events.append(frame["event"])

        try:
            await _open(comms, sessions)
            original = await comms.send(_message("send-original"))
            alias = await comms.send(_message("send-alias", duration=2))
            history = await _history(store, "send-alias")
            replay = await comms.send(_message("send-alias", actor=actor, duration=3))
            assert alias["receipt_id"] == replay["receipt_id"] == original["receipt_id"]
            await append_ingested_event(store, record, _user(tmux.pastes[0]), recent_limit=100)
            assert len(events) == len(tmux.pastes) == 1
            stamp = events[0]
            stamped = [r for r in await _history(store, stamp["request_id"]) if r["receipt_id"] == stamp["receipt_id"]]
            assert stamped and stamped[-1]["actor_stream_id"] == "operator:op-1", stamped
            assert await _history(store, "send-alias") == history
            physical = await store.get_send_receipt(STREAM, "send-original")
            assert physical["state"] == "landed" and physical["receipt_id"] == original["receipt_id"]
            assert physical["actor_stream_id"] == "operator:op-1" and physical["meta"]["voice"]["duration_s"] == 1
            assert (await store.get_send_receipt(STREAM, "send-alias"))["meta"]["voice"]["duration_s"] == 2
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("changed_replay", [False, True])
def test_changed_id_on_exact_alias_leaves_new_id_eligible(tmp_path, monkeypatch, changed_replay):
    """Cases 04/14: landed aliases stay exact after expiry and cannot relabel a fresh key."""
    async def run():
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            original = await comms.send(_message("send-original"))
            alias = await comms.send(_message("send-alias", duration=2))
            history = await _history(store, "send-alias")
            if changed_replay:
                replay = await comms.send(_message("send-alias", optimistic="optimistic-two", duration=3))
                assert replay["receipt_id"] == original["receipt_id"] and replay["submission_confirmed"]
            independent = await comms.send(_message("send-independent", optimistic="optimistic-two"))
            assert independent["submission_confirmed"] and not independent.get("coalesced"), independent
            assert independent["receipt_id"] != original["receipt_id"] and len(tmux.pastes) == 2
            assert await _history(store, "send-alias") == history
            monkeypatch.setattr(comms, "_send_dedupe_window_floor", lambda: "2099-01-01T00:00:00Z")
            for request in ("send-original", "send-alias"):
                replay = await comms.send(_message(request, optimistic="changed-again", text="changed body"))
                assert replay["receipt_id"] == original["receipt_id"] and replay["submission_confirmed"]
            assert alias["receipt_id"] == original["receipt_id"] and len(tmux.pastes) == 2
            assert await _history(store, "send-alias") == history
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["actor", "actor-trust", "optimistic", "text", "attachment", "target",
                                    "lifecycle", "expiry", "empty", "compatible"])
def test_rotated_key_admission_respects_logical_identity(tmp_path, monkeypatch, change):
    """Case 16: each identity dimension is changed independently."""
    async def run():
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            original = _message("send-original", optimistic="" if change == "empty" else "optimistic-one")
            fresh = {**original, "request_id": "send-fresh"}
            if change == "actor":
                fresh["_auth_context"] = {**AUTH, "operator_principal": "operator:op-2"}
            elif change == "actor-trust":
                fresh["_auth_context"] = {}
                fresh["actor_stream_id"] = "operator:op-1"
            elif change == "optimistic":
                fresh["optimistic_id"] = "optimistic-two"
            elif change == "text":
                fresh["text"] = "another caption"
            elif change == "attachment":
                fresh["attachments"] = [VALID]
            elif change == "target":
                await sessions.open(HOST, "other-target", provider="claude")
                fresh["stream_id"] = f"{HOST}:other-target"
            first = await comms.send(original)
            if change == "expiry":
                monkeypatch.setattr(comms, "_send_dedupe_window_floor", lambda: "2099-01-01T00:00:00Z")
            elif change == "lifecycle":
                await sessions.open(HOST, NAME, provider="claude", session_generation="replacement-generation")
            next_reply = await comms.send(fresh)
            assert first["submission_confirmed"] and next_reply["submission_confirmed"]
            compatible = change in ("compatible", "expiry")
            assert bool(next_reply.get("coalesced")) is compatible, next_reply
            assert (next_reply["receipt_id"] == first["receipt_id"]) is compatible
            assert len(tmux.pastes) == (1 if compatible else 2)
        finally:
            store.stop()

    asyncio.run(run())


def test_sliding_alias_window_is_inclusive_and_does_not_expire_proof(tmp_path, monkeypatch):
    """A late proof still belongs to the original operator message across multiple retries."""
    import store as store_module

    async def run():
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)
        events = []

        async def record(frame):
            events.append(frame["event"])

        try:
            await _open(comms, sessions)
            start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
            elapsed = 0

            def timestamp(offset=0):
                return (start + timedelta(seconds=elapsed + offset)).strftime("%Y-%m-%dT%H:%M:%SZ")

            monkeypatch.setattr(store_module, "iso_now", timestamp)
            monkeypatch.setattr(comms, "_send_dedupe_window_floor", lambda: timestamp(-60))
            original = await comms.send(_message("send-original"))
            elapsed = 59
            first_alias = await comms.send(_message("send-first-alias", duration=2))
            elapsed = 119
            last_alias = await comms.send(_message("send-last-alias", duration=3))
            assert first_alias["coalesced"] and last_alias["coalesced"]
            assert original["receipt_id"] == first_alias["receipt_id"] == last_alias["receipt_id"]
            elapsed = 181
            event = {**_user("same caption"), "timestamp": timestamp()}
            await append_ingested_event(store, record, event, recent_limit=100)
            assert events[0]["request_id"] == "send-last-alias"
            assert (await store.get_send_receipt(STREAM, "send-original"))["submission_confirmed"]
            assert (await store.get_send_receipt(STREAM, "send-first-alias"))["meta"]["voice"]["duration_s"] == 2
            assert (await store.get_send_receipt(STREAM, "send-last-alias"))["meta"]["voice"]["duration_s"] == 3
            assert len(tmux.pastes) == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_only_admission_rows_extend_rotated_window(tmp_path, monkeypatch):
    _rotated_admission(tmp_path, monkeypatch, operator=False)


def test_operator_retry_keeps_its_identity_after_the_window(tmp_path, monkeypatch):
    _rotated_admission(tmp_path, monkeypatch, operator=True)


def _rotated_admission(tmp_path, monkeypatch, *, operator):
    """Only callers outside operator chat still have a time limit on replay."""
    import store as store_module

    async def run():
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
            elapsed = 0

            def timestamp(offset=0):
                return (start + timedelta(seconds=elapsed + offset)).strftime("%Y-%m-%dT%H:%M:%SZ")

            monkeypatch.setattr(store_module, "iso_now", timestamp)
            monkeypatch.setattr(comms, "_send_dedupe_window_floor", lambda: timestamp(-60))
            finish = comms._send_result

            async def delayed_finish(*args, **kwargs):
                nonlocal elapsed
                elapsed = 59
                return await finish(*args, **kwargs)

            monkeypatch.setattr(comms, "_send_result", delayed_finish)
            message = _message("send-original")
            if not operator:
                message.pop("_auth_context")
            original = await comms.send(message)
            assert (await comms.send(message))["receipt_id"] == original["receipt_id"]
            elapsed = 61
            fresh = await comms.send(dict(message, request_id="send-fresh"))
            assert bool(fresh.get("coalesced")) is operator
            assert (fresh["receipt_id"] == original["receipt_id"]) is operator
            assert len(tmux.pastes) == (1 if operator else 2)
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("damage", ["wrong-receipt", "wrong-wire", "pre-watermark", "ambiguous-span", "notice"])
def test_ordinary_ingest_and_replay_reject_ineligible_user(tmp_path, damage):
    """Case 17: the ordinary replay path cannot upgrade unsafe evidence."""
    async def run():
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)

        async def discard(_frame):
            pass

        try:
            await _open(comms, sessions)
            message = _message("send-original")
            user = _user("same caption")
            if damage == "pre-watermark":
                assert await append_ingested_event(store, discard, user, recent_limit=100)
            original = await comms.send(message)
            assert not original["submission_confirmed"]
            if damage == "wrong-receipt":
                user.update(request_id="send-original", receipt_id="receipt-unrelated")
            elif damage == "wrong-wire":
                user["text"] = "unrelated caption"
            elif damage == "ambiguous-span":
                user["raw"]["bug_ref"] = "ambiguous_delivery_span"
            elif damage == "notice":
                user["raw"]["daemon_notice"] = True
            await append_ingested_event(store, discard, user, recent_limit=100)
            replay = await comms.send(message)
            ordinary = await store.get_send_receipt(STREAM, "send-original")
            assert not replay["submission_confirmed"] and not ordinary["submission_confirmed"]
            assert len(tmux.pastes) == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_attachment_user_proof_survives_caption_projection(tmp_path, monkeypatch):
    """Ingest keeps the proof digest when it replaces staged wire with the caption."""
    import comms as comms_module

    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)

    async def run():
        tmux = FakeTmux(submit_on_paste=False)
        comms, store, sessions = _new_comms(tmux, tmp_path)
        observed = []

        async def record(frame):
            observed.append(frame["event"])

        try:
            await _open(comms, sessions)
            message = {**_message("send-original"), "attachments": [VALID]}
            original = await comms.send(message)
            assert not original["submission_confirmed"] and tmux.pastes[0] != message["text"]
            assert original["attempts"] == 1
            await append_ingested_event(store, record, _user(tmux.pastes[0]), recent_limit=100)
            assert observed[0]["text"] == message["text"]
            assert observed[0]["receipt_id"] == original["receipt_id"]
            plain = await store.get_send_receipt(STREAM, message["request_id"])
            assert plain["submission_confirmed"] and plain["attempts"] == 1
            assert len(tmux.pastes) == 1
        finally:
            store.stop()

    asyncio.run(run())


def _legacy_row(conn, request, receipt, *, actor="operator:op-1", optimistic="optimistic-one",
                state="accepted", delivery="accepted", reason=None, meta=None, attempts=None):
    return _insert_send_receipt_row(
        conn, to_stream_id=STREAM, request_id=request, receipt_id=receipt, state=state,
        optimistic_id=optimistic, wire_digest=_send_wire_digest("same caption"), display_text="same caption",
        content_kind="text", attachments_json="[]", delivery=delivery, submission_confirmed=state == "landed",
        reason=reason, attempts=attempts, created_at=iso_now(), from_stream_id=None, actor_stream_id=actor,
        actor_trusted=True, meta_json=json.dumps(meta or {}),
    )


@pytest.mark.parametrize("foreign", [False, True])
def test_foreground_proof_checks_the_same_owner_as_ingest(tmp_path, foreign):
    """Case 17: the first proof poll sees a valid or an incompatible stamped USER."""
    from test_send_transcript_proof import SilentTmux, bare_ingest

    async def run():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        pump = bare_ingest(sessions)
        comms.ingest, comms.queue_map, comms.proof_wake = pump, pump.queue_map, pump.proof_wake
        paste = tmux.paste

        async def discard(_frame):
            pass

        async def paste_and_ingest(name, wire, *, on_enter=None):
            await paste(name, wire, on_enter=on_enter)
            history = await _history(store, "send-original")
            source = ["send-original", history[0]["receipt_id"]]
            if foreign:
                await store.submit(lambda conn: _legacy_row(
                    conn, "send-foreign", "receipt-foreign", actor="operator:op-2",
                    reason="coalesced_replay:send-original", meta={"_replay_source": source},
                ))
                event = _user(wire, request_id="send-foreign", receipt_id="receipt-foreign")
            else:
                event = _user(wire)
            assert await append_ingested_event(store, discard, event, recent_limit=100)

        tmux.paste = paste_and_ingest
        try:
            await _open(comms, sessions)
            result = await comms.send(_message("send-original"))
            receipt = await store.get_send_receipt(STREAM, "send-original")
            assert receipt["submission_confirmed"] is result["submission_confirmed"] is not foreign
            assert len(tmux.pastes) == 1
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("derived_landing", [False, True])
def test_inherited_foreign_mirror_stamp_cannot_prove_original(tmp_path, monkeypatch, derived_landing):
    """Case 13: use the exact historic stamp, including a previously written proof outcome."""
    import test_send_semantics

    async def run():
        path = str(tmp_path / "sessions.db")
        monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(path))
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            original = await comms.send(_message("send-original"))
            await comms.send(_message("send-alias"))
            source = ["send-original", original["receipt_id"]]
            event = _user("same caption", request_id="send-alias", receipt_id="receipt-foreign")

            def seed(conn):
                _legacy_row(conn, "send-alias", "receipt-foreign", actor="operator:op-2",
                            reason="coalesced_replay:send-original", meta={"_replay_source": source})
                if derived_landing:
                    row = conn.execute("SELECT meta_json FROM v2_send_receipts WHERE receipt_id=? ORDER BY rowid DESC LIMIT 1",
                                       (original["receipt_id"],)).fetchone()
                    data = json.loads(row["meta_json"])
                    proof = data["_input_proof"]
                    event_id = store._insert_session_event_conn(conn, STREAM, proof["proof_session_created_at"],
                                                                event, _identity_key(event))
                    conn.commit()
                    proof.update(proof_state="proven", proof_event_id=event_id)
                    _legacy_row(conn, *source, state="landed", delivery="landed", reason="late_user_proof", meta=data)

            await store.submit(seed)
            assert len(tmux.pastes) == 1
        finally:
            store.stop()

        store = Store(path)
        store.start()
        try:
            async def check_stamp(frame):
                assert frame["event"]["receipt_id"] == "receipt-foreign"

            await append_ingested_event(store, check_stamp, event, recent_limit=100)
            await append_ingested_event(store, check_stamp, event, recent_limit=100)
            original_row = await store.get_send_receipt(STREAM, source[0])
            assert not original_row["submission_confirmed"], original_row
            for key in (source[0], "send-alias", "send-new-alias"):
                claim = await store.claim_or_coalesce_send(
                    to_stream_id=STREAM, request_id=key, receipt_id="unwanted-claim", wire_text="same caption",
                    display_text="same caption", attachments=[], optimistic_id="optimistic-one",
                    actor_stream_id="operator:op-1", actor_trusted=True, window_floor="2000-01-01T00:00:00Z",
                )
                assert claim["coalesced"] and not claim["winner"]["submission_confirmed"], claim
            if derived_landing:
                lifecycle = await store.fetch_session(HOST, NAME)
                swept = await store.submit(lambda conn: _sweep_unproven_sends_conn(
                    conn, HOST, NAME, lifecycle["session_generation"], "terminated"))
                assert not swept
                assert not any(r["reason"] == "seat_closed_unproven" for r in await _history(store, source[0]))
                assert not await store.submit(lambda conn: conn.execute(
                    "SELECT 1 FROM v2_outbound_notices WHERE kind='send_swept'").fetchone())
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("valid_history", [False, True])
def test_inherited_confirmed_alias_with_changed_id_cannot_suppress_send(tmp_path, monkeypatch, valid_history):
    """Case 15: plain lookup sees the original correlation before admission runs."""
    import test_send_semantics

    async def run():
        path = str(tmp_path / "sessions.db")
        monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(path))
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            original = await comms.send(_message("send-original"))
            if valid_history:
                await comms.send(_message("send-alias"))
            await store.submit(lambda conn: _legacy_row(
                conn, "send-alias", "receipt-old-poison", optimistic="optimistic-two", state="landed",
                delivery="landed", reason="coalesced_replay:send-original",
                meta={"_replay_source": ["send-original", original["receipt_id"]]}, attempts=1))
        finally:
            store.stop()

        store = Store(path)
        store.start()
        try:
            alias = await store.get_send_receipt(STREAM, "send-alias")
            assert alias["submission_confirmed"] is valid_history, alias
            if valid_history:
                assert alias["optimistic_id"] == "optimistic-one", alias
            physical = await store.get_send_receipt(STREAM, "send-original")
            assert physical["submission_confirmed"] and physical["receipt_id"] == original["receipt_id"]
            fresh = await store.claim_or_coalesce_send(
                to_stream_id=STREAM, request_id="send-independent", receipt_id="receipt-independent",
                wire_text="same caption", display_text="same caption", attachments=[], optimistic_id="optimistic-two",
                actor_stream_id="operator:op-1", actor_trusted=True, window_floor="2000-01-01T00:00:00Z",
            )
            assert not fresh["coalesced"] and fresh["receipt"]["receipt_id"] == "receipt-independent"
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("archived_copy", ["same", "archive-only", "conflicting"])
def test_bound_user_archive_copies_preserve_only_the_same_occurrence(tmp_path, monkeypatch, archived_copy):
    """Case 17: revalidation binds retained copies to the original exact USER."""
    import test_send_semantics
    from test_send_receipt_late_proof import _copy_to_archive

    async def run():
        path = str(tmp_path / "sessions.db")
        monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(path))
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)

        async def discard(_frame):
            pass

        try:
            await _open(comms, sessions)
            request = "send-original"
            original = await comms.send(_message(request))
            anchor = await append_ingested_event(store, discard, _user(tmux.pastes[0]), recent_limit=100)
            assert (await store.get_send_receipt(STREAM, request))["submission_confirmed"]
            durable = await store.submit(lambda conn: dict(conn.execute(
                "SELECT * FROM session_event_tail WHERE event_id=?", (anchor,),
            ).fetchone()))
            if archived_copy == "conflicting":
                payload = json.loads(durable["event_json"])
                durable["event_json"] = json.dumps({**payload, "receipt_id": "unrelated-receipt"})
            await asyncio.to_thread(_copy_to_archive, tmp_path, durable)
            if archived_copy == "archive-only":
                def move(conn):
                    with conn:
                        conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (anchor,))

                await store.submit(move)
        finally:
            store.stop()

        reopened = Store(path)
        reopened.start()
        try:
            read = await reopened.get_send_receipt(STREAM, request)
            assert read["receipt_id"] == original["receipt_id"]
            assert read["submission_confirmed"] is (archived_copy != "conflicting")
            assert len(tmux.pastes) == 1
        finally:
            reopened.stop()

    asyncio.run(run())


@pytest.mark.parametrize("prior_occurrence", ["none", "hot", "archived", "identical-copies"])
def test_unbound_user_counts_distinct_occurrences_across_archive_and_hot(tmp_path, monkeypatch, prior_occurrence):
    import test_send_semantics
    from test_send_receipt_late_proof import _copy_to_archive

    async def run():
        path = str(tmp_path / "sessions.db")
        monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(path))
        tmux = FakeTmux(fail_phase="body_maybe_pasted")
        comms, store, sessions = _new_comms(tmux, tmp_path)
        request = "send-original"
        try:
            await _open(comms, sessions)
            original = await comms.send(_message(request))
            event = _user(tmux.pastes[0], request_id=request, receipt_id=original["receipt_id"])
            if prior_occurrence != "none":
                first = event if prior_occurrence == "identical-copies" else {
                    **event, "raw": {**event["raw"], "jsonl_record_uuid": "first-user"},
                }
                first = await store.stamp_event_with_send_receipt(first)
                session = await store.fetch_session(HOST, NAME)

                def persist_before_binding(conn):
                    with conn:
                        anchor = store._insert_session_event_conn(
                            conn, STREAM, session["created_at"], first, _identity_key(first),
                        )
                    return dict(conn.execute("SELECT * FROM session_event_tail WHERE event_id=?", (anchor,)).fetchone())

                durable = await store.submit(persist_before_binding)
                if prior_occurrence in {"archived", "identical-copies"}:
                    await asyncio.to_thread(_copy_to_archive, tmp_path, durable)

                if prior_occurrence == "archived":
                    def move(conn):
                        with conn:
                            conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (durable["event_id"],))

                    await store.submit(move)
        finally:
            store.stop()

        store = Store(path)
        store.start()
        try:
            async def discard(_frame):
                pass

            assert not (await store.get_send_receipt(STREAM, request))["submission_confirmed"]
            inserted = await append_ingested_event(store, discard, event, recent_limit=100)
            assert (inserted is None) == (prior_occurrence == "identical-copies")
            read = await store.get_send_receipt(STREAM, request)
            assert read["receipt_id"] == original["receipt_id"]
            assert read["submission_confirmed"] is (prior_occurrence in {"none", "identical-copies"})
            assert len(tmux.pastes) == 1
        finally:
            store.stop()

    asyncio.run(run())
