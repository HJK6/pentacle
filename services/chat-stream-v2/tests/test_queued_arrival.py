"""Physical operator receipts, from native admission through retained readback."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from claude_jsonl_norm import normalize_claude_jsonl_record
from codex_rollout_norm import normalize_codex_rollout_record
from ingest import _identity_key
from store import physical_send_user_occurrence
from test_send_user_occurrence import (HOST, NAME, PEER, PEER_AUTH, REQUEST, STREAM, _message, _open, iso_now,
                                       ledger, queued, quote, stored)  # noqa: F401


def arrival(key, text="same caption", provider="claude"):
    if provider == "claude":
        return queued(key, text)
    if provider == "codex":
        payload = dict(type="message", role="user", id=key, content=[dict(type="input_text", text=text)])
        event, = normalize_codex_rollout_record(dict(type="response_item", timestamp=iso_now(), payload=payload),
                                               host=HOST, session_name=NAME, session_id="same-session")
    else:
        event, = normalize_claude_jsonl_record(dict(type="user", uuid=key, timestamp=iso_now(),
                                                  message=dict(content=text)), host=HOST, session_name=NAME)
    return dict(event, stream_id=STREAM)


async def send(ledger, key, text="same caption"):
    result = await ledger.comms.send(_message(key, optimistic=key, text=text))
    assert result["delivery"] == "committed_pending_proof"
    return result["receipt_id"]


async def binding(ledger, key, receipt, text="same caption"):
    def read(conn):
        found = physical_send_user_occurrence(conn, STREAM, (key, receipt), text)
        ids = {r[0] for r in conn.execute(
            "SELECT json_extract(meta_json,'$._input_proof.proof_event_id') FROM v2_send_receipts "
            "WHERE request_id=? AND receipt_id=?", (key, receipt)) if r[0] is not None}
        assert ids == ({found.anchor} if found else set())
        return found.anchor if found else None
    return await ledger.store.submit(read)


@pytest.mark.parametrize("kind", ["idle", "queued", "recorded"])
def test_quote_neither_confirms_nor_vetoes(ledger, kind):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        rid = await send(ledger, REQUEST)
        if kind == "idle":
            await ledger.ingest(arrival("quote", 'They said "same caption".', "idle"))
        else:
            await quote(ledger, "quote", kind == "recorded")
        original, = await stored(ledger)
        expected = 'They said "same caption".' if kind == "idle" else 'quote: they wrote "same caption" and wait.'
        assert not original.get("receipt_id")
        if kind == "recorded":
            assert original["text"].endswith(expected)
        else:
            assert original["text"] == expected
        assert "native_segment_span" not in original["raw"]
        assert not (await ledger.store.get_send_receipt(STREAM, REQUEST))["submission_confirmed"]
        assert await binding(ledger, REQUEST, rid) is None
        own = await ledger.ingest(queued("own"))
        assert await binding(ledger, REQUEST, rid) == own
        await ledger.archive(own)
        ledger.reopen()
        assert await binding(ledger, REQUEST, rid) == own
    asyncio.run(run())


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("count", [2, 3])
def test_each_equal_arrival_consumes_one_open_request(ledger, count, provider):
    async def run():
        await ledger.sessions.open(HOST, NAME, provider=provider)
        keys = [f"send-{i}" for i in range(count)]
        receipts = [await send(ledger, k) for k in keys]
        assigned = []
        for i in range(count):
            item = arrival(f"own-{i}", provider=provider)
            assigned.append(await ledger.ingest(item))
            assert await ledger.ingest(item) is None
            assert [await binding(ledger, k, r) for k, r in zip(keys, receipts)] == assigned + [None] * (count - i - 1)
            if i == 0:
                ledger.reopen()
        await ledger.ingest(arrival("surplus", provider=provider))
        assert [await binding(ledger, k, r) for k, r in zip(keys, receipts)] == assigned
        assert (await stored(ledger))[-1].get("receipt_id") is None
    asyncio.run(run())


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("retry", [True, False])
def test_failed_first_attempt_does_not_own_arrival(ledger, provider, retry):
    async def run():
        from sessions import VerbError
        await ledger.sessions.open(HOST, NAME, provider=provider)
        refusal = AsyncMock(return_value="pane_in_mode") if retry else AsyncMock(
            side_effect=VerbError("paste_failed", "not loaded", phase="not_started"))
        with patch.object(ledger.tmux, "paste", refusal):
            first = await ledger.comms.send(_message(REQUEST, optimistic=REQUEST))
        assert first["delivery"] == "not_landed"
        key = REQUEST if retry else "send-next"
        rid = await send(ledger, key)
        own = await ledger.ingest(arrival("own", provider=provider))
        assert await binding(ledger, key, rid) == own
        assert await binding(ledger, REQUEST, first["receipt_id"]) is None
    asyncio.run(run())


@pytest.mark.parametrize("body", ["same caption", "same caption plus more", "same caption twice same caption"])
def test_later_message_keeps_both_bindings(ledger, body):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        first = await send(ledger, REQUEST)
        one = await ledger.ingest(queued("own"))
        second = await send(ledger, "send-next", body)
        two = await ledger.ingest(queued("next", body))
        assert await binding(ledger, REQUEST, first) == one
        assert await binding(ledger, "send-next", second, body) == two
    asyncio.run(run())


@pytest.mark.parametrize("ending", [" ", "\n", "\r\n"])
def test_existing_normalization(ledger, ending):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        rid = await send(ledger, REQUEST)
        own = await ledger.ingest(queued("own", "same caption" + ending))
        assert await binding(ledger, REQUEST, rid) == own
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["ordered", "backward", "extra", "wrong-gap", "tell-first", "tell-last",
                                  "notice-first", "notice-last"])
def test_only_complete_stored_joins(ledger, mode):
    async def run():
        await _open(ledger.comms, ledger.sessions)

        async def tagged():
            if mode.startswith("notice"):
                await ledger.comms.deliver_outbound_notice(dict(to_stream_id=STREAM, stream_id=STREAM,
                                                               tell_id="note", message="other message"))
            else:
                await ledger.comms.tell(dict(to_stream_id=STREAM, from_stream_id=PEER, _auth_context=PEER_AUTH,
                                             tell_id="note", message="other message"))
            return ledger.tmux.pastes[-1]

        if mode.endswith("-first"):
            other = await tagged()
        rid = await send(ledger, REQUEST)
        if mode.endswith("-last"):
            other = await tagged()
        if not mode.startswith(("tell", "notice")):
            other = "other message"
            second = await send(ledger, "send-next", other)
        parts = ["same caption", other]
        if mode == "backward" or mode.endswith("-first"):
            parts.reverse()
        text = (" " if mode == "wrong-gap" else "\n").join(parts) + ("!" if mode == "extra" else "")
        await ledger.ingest(queued("joined", text))
        expect = mode == "ordered" or mode.startswith(("tell", "notice"))
        assert bool(await binding(ledger, REQUEST, rid)) == expect
        if not mode.startswith(("tell", "notice")):
            assert bool(await binding(ledger, "send-next", second, other)) == expect
    asyncio.run(run())


@pytest.mark.parametrize("duplicate", [False, True])
def test_equal_inputs_in_one_codex_push(ledger, duplicate):
    from test_event_push import _push, _sink

    async def run():
        await ledger.sessions.open(HOST, NAME, provider="codex", pane_pid="4321")
        first = await send(ledger, REQUEST)
        second = await send(ledger, "send-next")
        sink, _, _ = _sink(ledger.store)
        inputs = [dict(arrival(k, provider="codex"), source_pane_pid="4321") for k in ("left", "right")]
        if duplicate:
            inputs.insert(1, inputs[0])
        for count in (2, 0):
            result = await sink.handle_push(_push(sink, inputs, host=HOST))
            assert result["type"] == "event.push.ok" and result["inserted"] == count, result
        assert [e.get("receipt_id") for e in await stored(ledger)] == [first, second]
        assert await binding(ledger, REQUEST, first) < await binding(ledger, "send-next", second)
    asyncio.run(run())


def test_arrival_after_queue_admission_keeps_its_binding(ledger):
    from test_send_transcript_proof import bare_ingest

    async def run():
        await ledger.sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
        pump = bare_ingest(ledger.sessions)
        ledger.comms.ingest, ledger.comms.queue_map = pump, pump.queue_map
        ledger.tmux.on_paste = lambda text: pump.queue_map.add(STREAM, text)
        original = await ledger.comms.send(_message(REQUEST, optimistic=REQUEST))
        assert original.get("provider_queued")
        item = queued("own")
        own = await ledger.ingest(item, hold=True)
        ledger.reopen()
        assert await ledger.ingest(item) is None
        assert await binding(ledger, REQUEST, original["receipt_id"]) == own
        await ledger.ingest(queued("extra"))
        assert await binding(ledger, REQUEST, original["receipt_id"]) == own
    asyncio.run(run())


def test_old_bound_cut_remains_valid_after_archive(ledger):
    from native_input_legacy import split_native_input

    async def run():
        await _open(ledger.comms, ledger.sessions)
        rid = await send(ledger, REQUEST)
        source = arrival("old", "old prefix: same caption", "idle")
        _, piece = await ledger.store.submit(lambda c: split_native_input(c, source))
        stamped = await ledger.store.stamp_event_with_send_receipt(piece)
        assert stamped["receipt_id"] == rid
        seq = await ledger.store.append_session_event(STREAM, stamped, identity=_identity_key(piece), limit=100)
        assert await binding(ledger, REQUEST, rid) is None

        def legacy(conn):
            with conn:
                conn.execute("""UPDATE v2_send_receipts SET state='landed',delivery='landed',
                    reason='late_user_proof',submission_confirmed=1,
                    meta_json=json_set(meta_json,'$._input_proof.proof_event_id',?,
                        '$._input_proof.proof_state','proven')
                    WHERE receipt_id=? AND delivery='committed_pending_proof'""", (seq, rid))
        await ledger.store.submit(legacy)
        await ledger.archive(seq)
        ledger.reopen()
        assert await binding(ledger, REQUEST, rid) == seq

        def filed_input(conn):
            import thread_filing
            import thread_tags as tags
            return thread_filing._proven_input(conn, tags.receipt_rows(conn, REQUEST, STREAM),
                                                STREAM, tags.archived_event_table(conn))["event_id"]

        assert await ledger.store.read_history(filed_input) == seq
        assert (await ledger.store.get_send_receipt(STREAM, REQUEST))["submission_confirmed"]
    asyncio.run(run())


@pytest.mark.parametrize("variant", ["own", "quote", "wrong-order"])
def test_arrival_inside_the_send_window(ledger, monkeypatch, variant):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        if variant == "wrong-order":
            await send(ledger, "older", "older text")
        paste = ledger.tmux.paste
        async def echo(name, wire, **kwargs):
            await paste(name, wire, **kwargs)
            text = {"own": wire, "quote": f'They said "{wire}"', "wrong-order": wire + "\nolder text"}[variant]
            await ledger.ingest(queued("fast", text))
        monkeypatch.setattr(ledger.tmux, "paste", echo)
        result = await ledger.comms.send(_message(REQUEST, optimistic=REQUEST))
        assert result["submission_confirmed"] == (variant == "own")
        assert bool(await binding(ledger, REQUEST, result["receipt_id"])) == (variant == "own")
    asyncio.run(run())


def test_local_codex_batch_pairs_equal_inputs(ledger):
    from ingest import _StreamIngest, _close_stream
    from test_ingest import _codex_ingest, _codex_row

    async def run():
        await ledger.sessions.open(HOST, NAME, provider="codex", pane_pid="8123")
        first = await send(ledger, REQUEST)
        second = await send(ledger, "send-next")
        path = ledger.path / "rollout.jsonl"
        records = [dict(type="session_meta", timestamp=iso_now(), payload=dict(id="same-session",
                                                                              session_id="same-session"))]
        for key in ("first", "second"):
            records.append(dict(type="response_item", timestamp=iso_now(), payload=dict(type="message", role="user",
                                id=key, content=[dict(type="input_text", text="same caption")])))
        path.write_text("".join(json.dumps(record) + "\n" for record in records))
        state = _StreamIngest()
        try:
            row = await _codex_row(ledger.store, path, STREAM)
            ingest = _codex_ingest(ledger.store)
            ingest.local_host = HOST
            assert await ingest._ingest_stream(row, state, 500) == 2
        finally:
            _close_stream(state)
        assert await binding(ledger, REQUEST, first) < await binding(ledger, "send-next", second)
    asyncio.run(run())


def test_join_must_not_skip_a_pending_request(ledger):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        first = await send(ledger, REQUEST)
        await send(ledger, "omitted", "not included")
        last = await send(ledger, "last", "last message")
        await ledger.ingest(queued("missing", "same caption\nlast message"))
        assert await binding(ledger, REQUEST, first) is None
        assert await binding(ledger, "last", last, "last message") is None
    asyncio.run(run())


def test_alias_uses_one_physical_queue_binding(ledger):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        rid = await send(ledger, REQUEST)
        alias = await ledger.comms.send(_message("alias", optimistic=REQUEST))
        assert alias["coalesced"] and alias["receipt_id"] == rid
        first = await ledger.ingest(queued("own"))
        assert (await stored(ledger))[0]["request_id"] == "alias"
        assert await binding(ledger, REQUEST, rid) == first
    asyncio.run(run())


def test_archive_replay_does_not_spend_a_second_claim(ledger):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        first = await send(ledger, REQUEST)
        second = await send(ledger, "send-next")
        original = queued("first")
        one = await ledger.ingest(original)
        await ledger.archive(one)
        ledger.reopen()
        await ledger.ingest(original)
        assert await binding(ledger, REQUEST, first) == one
        assert await binding(ledger, "send-next", second) is None
        two = await ledger.ingest(queued("second"))
        assert await binding(ledger, "send-next", second) == two
        assert await binding(ledger, REQUEST, first) == one
    asyncio.run(run())
