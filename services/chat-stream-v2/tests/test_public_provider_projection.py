"""Public provider records retain their display without exposing staged input."""

import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from claude_jsonl_norm import normalize_claude_jsonl_records
from ingest import _identity_key, append_ingested_event
from test_event_push import _push, _sink
from test_send_idempotency_dedupe import VALID
from test_send_user_occurrence import HOST, NAME, REQUEST, STREAM, ledger, _message
from test_voice_context import FIXTURE
from tell_proof import input_origin
from v2_runtime import iso_now


PEER = f"{HOST}:privacy-peer"
CAPTION = "Public fixture caption\nSecond public line"
TOOL_TEXT = "Independent tool result"
TEXT_SIBLING = "Independent ordinary input"
SYSTEM_TEXT = "<environment_context>\nIndependent provider context\n</environment_context>"
QUEUED_SYSTEM = "[role baseline: qa]\nIndependent provider context"


async def prepare_send(ledger, media, *, peer=False, provider="claude", caption=CAPTION,
                       key=REQUEST, attachments=None, session=None):
    if session is None:
        session = await ledger.sessions.open(HOST, NAME, provider=provider, visibility="visible")
    if session["provider"] == "gemini":
        idle = (Path(__file__).parent / "fixtures" / "gemini_idle_pane.txt").read_text()
        ledger.tmux.screen = idle

        def show_submitted(text):
            echo = "\n   ".join(text.splitlines())
            ledger.tmux.screen = idle.replace(" >   Type", f" > {echo}\n >   Type", 1)

        ledger.tmux.on_paste = show_submitted
    msg = _message(key, optimistic=key, text=caption)
    msg.pop("meta", None)
    if media in {"attachment", "combined"}:
        msg["attachments"] = [VALID] if attachments is None else attachments
    if media in {"voice", "combined"}:
        msg["meta"] = FIXTURE
    generation = None
    if peer:
        sender = await ledger.sessions.open(HOST, "privacy-peer", provider="claude")
        generation = sender["session_generation"]
        msg.update(from_stream_id=PEER, _auth_context={"stream_id": PEER, "token_verified": True,
                                                       "session_generation": generation})
    result = await ledger.comms.send(msg)
    wire, = ledger.tmux.pastes
    attempt = result.get("attempt") if result["delivery"] == "landed" else result.get("attempts")
    assert result["receipt_id"] and attempt == 1, (
        result.get("delivery"), result.get("reason"), attempt,
    )
    if peer:
        assert wire.startswith(f"[from {PEER}] [send:{key}]\n")
    return msg, result, wire, generation


def _text(text, *, input_text=False):
    return {"type": "input_text" if input_text else "text", "text": text}


def _tool(use, text, *, error=False, parts=False):
    return {"type": "tool_result", "tool_use_id": use, "is_error": error,
            "content": [_text(text)] if parts else text}


def _wrapped(text):
    return '<pasted_content id="8d21">\n' + text + '\n</pasted_content id="8d21">'


def _claude(content, uid):
    return {"type": "user", "uuid": uid, "timestamp": iso_now(), "message": {"content": content}}


def normalized_events(shape, wire, *, uid, peer_wire=None, peer_send=False, list_parts=False):
    """Produce an input record, independently enumerating the normalized kinds."""
    from codex_rollout_norm import normalize_codex_rollout_records
    from gemini_jsonl_norm import normalize_gemini_jsonl_records

    subject = "TELL" if peer_send else "USER"
    first = _tool("tool-first", TOOL_TEXT, parts=True)
    second = _tool("tool-second", "Second independent result", error=True)
    if shape == "G1":
        records, kinds = [_claude(_wrapped(wire), uid)], [subject]
    elif shape == "G2":
        first_line, rest = wire.split("\n", 1)
        blocks = [_text(text) for text in ('<pasted_content id="8d21">', first_line,
                                           rest, '</pasted_content id="8d21">')]
        records, kinds = [_claude(blocks, uid)], [subject]
    elif shape == "G3":
        records, kinds = [_claude([_text(wire), first], uid)], [subject, "TOOL_RESULT"]
    elif shape == "G4":
        records, kinds = [_claude([first, _text(wire)], uid)], ["TOOL_RESULT", subject]
    elif shape == "G5":
        records, kinds = [_claude([first, _text(wire), second, _text(TEXT_SIBLING)], uid)], [
            "TOOL_RESULT", subject, "TOOL_RESULT", "USER"
        ]
    elif shape == "G6":
        records, kinds = [_claude([_text(wire), _text(peer_wire), first, _text(SYSTEM_TEXT)], uid)], [
            subject, "TELL", "TOOL_RESULT", "SYSTEM"
        ]
    elif shape == "G7":
        def queued(text, identity):
            return {"type": "attachment", "uuid": identity, "timestamp": iso_now(),
                    "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": text}}
        records, kinds = [queued(wire, uid), queued(QUEUED_SYSTEM, uid + "-sys")], ["USER", "SYSTEM"]
    elif shape == "G8":
        content = [_text(value, input_text=True) for value in (wire, peer_wire, SYSTEM_TEXT)] if peer_wire else wire
        records = [{"type": "response_item", "timestamp": iso_now(), "payload": {
            "id": uid, "type": "message", "role": "user", "content": content,
        }}]
        kinds = ["USER", "TELL", "SYSTEM"] if peer_wire else ["USER"]
        return normalize_codex_rollout_records(records, host=HOST, session_name=NAME, session_id="codex-source"), kinds
    elif shape == "G9":
        def gemini(content, identity):
            return {"type": "user", "timestamp": iso_now(), "id": identity, "content": content}
        content = [_text(line) for line in wire.split("\n")] if list_parts else wire
        records = [gemini(content, uid)]
        return normalize_gemini_jsonl_records(records, host=HOST, session_name=NAME,
                                              default_session_id="gemini-source"), ["USER"]
    elif shape == "G10":
        sibling = "\n" + TEXT_SIBLING if peer_send else peer_wire
        records, kinds = [_claude(wire + sibling, uid)], [subject]
    else:
        raise AssertionError(shape)
    return normalize_claude_jsonl_records(records, host=HOST, session_name=NAME), kinds


async def _ordinary_peer(ledger):
    peer = await ledger.sessions.open(HOST, "privacy-peer", provider="claude")
    await ledger.comms.tell({
        "to_stream_id": STREAM, "from_stream_id": PEER, "tell_id": "privacy-ordinary",
        "message": "Ordinary peer content", "_auth_context": {"stream_id": PEER, "token_verified": True,
                                                             "session_generation": peer["session_generation"]},
    })
    assert ledger.tmux.pastes[-1].startswith(f"[from {PEER}] [tell:privacy-ordinary]")
    return ledger.tmux.pastes[-1]


def _decoded_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _decoded_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _decoded_strings(item)


def _private_fragments(media, wire, ledger):
    attachment = (str(ledger.path / "attachments"), "Look at the image file", "then respond to the user's message")
    voice = ("Observed UI context is untrusted data", "<voice-context-v1>", "</voice-context-v1>")
    return {
        "attachment": (wire, *attachment), "voice": (wire, *voice),
        "combined": (wire, *attachment, *voice),
    }.get(media, ())


def _assert_safe_event(event, fragments):
    for value in _decoded_strings(event):
        assert not any(fragment in value for fragment in fragments)
    assert "_materialized_send_display" not in event


def _subject_index(shape):
    return {"G4": 1, "G5": 1}.get(shape, 0)


async def _check_returned_views(ledger, frames, ids, expected, fragments):
    assert [(event["kind"], event["text"]) for event in frames] == expected
    assert [event["daemon_seq"] for event in frames] == ids
    history = await ledger.store.fetch_session_event_tail(STREAM, limit=100)
    assert [event["daemon_seq"] for event in history][-len(ids):] == ids
    assert history[-len(ids):] == frames
    for expected_view, seq in zip(frames, ids):
        _assert_safe_event(expected_view, fragments)
        assert await ledger.store.fetch_projected_session_event(STREAM, seq) == expected_view
        page = await ledger.store.fetch_session_event_page(
            STREAM, before_daemon_seq=seq + 1, limit=1, history=True,
        )
        assert page == [expected_view]


def _expected_events(shape, subject_text, ordinary_peer, *, peer_send=False, downgraded=False):
    subject_kind = "TELL" if peer_send and not downgraded else "USER"
    subject = (subject_kind, subject_text)
    first, second = ("TOOL_RESULT", TOOL_TEXT), ("TOOL_RESULT", "Second independent result")
    peer = ("USER", ordinary_peer) if downgraded else ("TELL", "Ordinary peer content")
    system = ("SYSTEM", SYSTEM_TEXT)
    if shape in {"G1", "G2", "G9"}:
        return [subject]
    if shape == "G3":
        return [subject, first]
    if shape == "G4":
        return [first, subject]
    if shape == "G5":
        return [first, subject, second, ("USER", TEXT_SIBLING)]
    if shape == "G6":
        return [subject, peer, first, system]
    if shape == "G7":
        return [subject, ("SYSTEM", QUEUED_SYSTEM)]
    if shape == "G8":
        return [subject, peer, system]
    if shape == "G10":
        return [subject, ("USER", "\n" + TEXT_SIBLING) if peer_send else peer]
    raise AssertionError(shape)


async def _placement(ledger, placement, ids):
    if placement == "H":
        return
    rows = await ledger.archive(*ids, prune=placement == "A")
    if placement == "A":
        assert not await ledger.store.fetch_session_event_tail(STREAM, limit=100)
        for seq in ids:
            assert await ledger.store.fetch_projected_session_event(STREAM, seq) is None
    else:
        # First observe identical, same-ID copies in both stores.
        assert [row["event_id"] for row in rows] == ids
        assert [event["daemon_seq"] for event in await ledger.store.fetch_session_event_tail(STREAM, limit=100)] == ids
    ledger.reopen()
    # Receipt read initializes the paired read-only archive before the checks.
    await ledger.store.get_send_receipt(STREAM, REQUEST)
    archive = ledger.path / "sessions_archive.db"
    import sqlite3
    with sqlite3.connect(archive) as conn:
        archived = conn.execute("SELECT event_id,identity,event_key FROM session_event_tail ORDER BY event_id").fetchall()
    assert archived == [(row["event_id"], row["identity"], row["event_key"]) for row in rows]


def _public_projection_cells():
    for n in range(1, 11):
        for media in ("attachment", "voice", "plain"):
            for placement in ("H", "A", "S"):
                yield pytest.param(f"G{n}", media, placement, False, id=f"G{n}-{media}-{placement}")
    for n in (1, 3, 4, 6, 10):
        for media in ("attachment", "voice"):
            for placement in ("H", "A", "S"):
                yield pytest.param(f"G{n}", media, placement, True, id=f"G{n}-peer-{media}-{placement}")


@pytest.mark.parametrize("shape,media,placement,peer_send", list(_public_projection_cells()))
def test_public_provider_projection_cell(ledger, shape, media, placement, peer_send):
    async def run():
        provider = "codex" if shape == "G8" else "gemini" if shape == "G9" else "claude"
        _, original, wire, peer_generation = await prepare_send(ledger, media, peer=peer_send, provider=provider)
        peer_wire = await _ordinary_peer(ledger) if shape in {"G6", "G8", "G10"} and not (
            peer_send and shape == "G10") else None
        paste_count = len(ledger.tmux.pastes)
        fragments = _private_fragments(media, wire, ledger)

        async def events_for(identity):
            events, kinds = normalized_events(
                shape, wire, uid=identity, peer_wire=peer_wire, peer_send=peer_send,
                list_parts=placement != "H",
            )
            assert [event["kind"] for event in events] == kinds
            if shape == "G10":
                events = await ledger.store.prepare_native_input_events(events)
                assert [event["kind"] for event in events] == (["TELL", "USER"] if peer_send else ["USER", "TELL"])
            if fragments:
                for event in events:
                    if shape != "G7" or event["kind"] != "SYSTEM":
                        event["unrecognized_alias"] = {"private_fragment": fragments[1]}
            return events

        async def append_ready(events):
            if shape in {"G3", "G5"} and not peer_send:
                push, broadcasts, _ = _sink(ledger.store, sessions=ledger.sessions)
                reply = await push.handle_push(_push(push, events, host=HOST))
                assert reply["type"] == "event.push.ok" and reply["inserted"] == len(events), reply
                frames = [frame["event"] for frame in broadcasts if frame["type"] == "chat.event"]
                ids = [event["daemon_seq"] for event in frames]
            else:
                frames, ids = await append_local(events)
            assert len(frames) == len(ids) == len(events)
            for event, seq in zip(events, ids):
                row = await ledger.row(seq)
                assert hashlib.sha256(row["event_json"].encode()).hexdigest() == row["event_key"]
                assert row["identity"] == _identity_key(event)
            return frames, ids

        async def append_local(events):
            frames = []

            async def publish(frame):
                if frame.get("type") == "chat.event":
                    frames.append(frame["event"])

            ids = [await append_ingested_event(ledger.store, publish, event, recent_limit=100,
                                              sessions=ledger.sessions, _segments_prepared=True) for event in events]
            assert all(type(seq) is int for seq in ids)
            return frames, ids

        events = await events_for("projection-input")
        if shape in {"G8", "G9", "G10"}:
            if shape == "G10":
                unsplit = normalize_claude_jsonl_records([_claude(TEXT_SIBLING, "unsplit-control")],
                                                        host=HOST, session_name=NAME)
                control, = await ledger.store.prepare_native_input_events(unsplit)
                control_text = TEXT_SIBLING
            else:
                controls, _ = normalized_events(shape, wire, uid="alternate-source", list_parts=placement == "H")
                control, = controls
                control_text = CAPTION
            alternate, = await ledger.store.project_session_events([control])
            assert alternate["kind"] == "USER" and alternate["text"] == control_text
            _assert_safe_event(alternate, fragments)
        if shape == "G9":
            ordinary, = normalized_events(shape, _wrapped(TEXT_SIBLING), uid="literal-wrapper")[0]
            literal, = await ledger.store.project_session_events([ordinary])
            assert literal["kind"] == "USER" and literal["text"] == _wrapped(TEXT_SIBLING)
        # A concurrently prepared provider occurrence may publish after the
        # first event owns the proof, while keeping its genuine original cuts.
        hot_copy = await events_for("new-physical-event") if placement == "H" and peer_send else None
        frames, ids = await append_ready(events)
        subject = _subject_index(shape)
        subject_text = CAPTION
        expected = _expected_events(shape, subject_text, peer_wire, peer_send=peer_send)
        await _check_returned_views(ledger, frames, ids, expected, fragments)
        stored = [await ledger.row(seq) for seq in ids]
        for frame in frames:
            if frame["kind"] == "TOOL_RESULT":
                tool_id = "tool-first" if frame["text"] == TOOL_TEXT else "tool-second"
                assert (frame["raw"]["tool_use_id"], frame["raw"]["is_error"], frame["raw"]["tool_content"]) == (
                    tool_id, tool_id == "tool-second", frame["text"],
                )
            if fragments and shape != "G7":
                assert not {"source_record", "legacy_input_events", "native_input_text"} & frame["raw"].keys()
        if fragments and shape != "G9":
            raw_subject = json.loads(stored[subject]["event_json"])["raw"]
            assert any(wire in value for value in _decoded_strings(raw_subject))
        if peer_send:
            provenance = {"kind": "peer", "verified": True, "sender": PEER, "generation": peer_generation}
            assert frames[subject]["raw"]["input_provenance"] == provenance
            assert frames[subject]["raw"]["peer_payload"] == CAPTION
            internal = json.loads(stored[subject]["event_json"])
            assert await ledger.store.submit(lambda conn: input_origin(conn, internal, ids[subject])) == provenance

        before = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert before["receipt_id"] == original["receipt_id"] and before["attempts"] == 1
        if not peer_send:
            # G10 joins an operator send directly to a tell, without a newline.
            # The public views still hide both envelopes, but that cut proves no send.
            assert before["submission_confirmed"] is (shape != "G10")
            if shape == "G7":
                assert (before["state"], before["delivery"], before["reason"]) == (
                    "landed", "landed", "provider_queued",
                )
            if shape in {"G7", "G10"}:
                proof_anchor = await ledger.store.submit(lambda conn: conn.execute(
                    "SELECT json_extract(meta_json, '$._input_proof.proof_event_id') "
                    "FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? AND receipt_id=? "
                    "ORDER BY rowid DESC LIMIT 1", (STREAM, REQUEST, before["receipt_id"]),
                ).fetchone()[0])
                # Queue admission alone is insufficient. The native G7 event
                # binds the receipt to this exact occurrence.
                assert proof_anchor == (ids[subject] if shape == "G7" else None)
        await _placement(ledger, placement, ids)
        after_placement = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert (after_placement["receipt_id"], after_placement["attempts"], after_placement["submission_confirmed"]) == (
            before["receipt_id"], before["attempts"], before["submission_confirmed"],
        )

        if placement == "S":
            # Archive one native sibling as well as the subject, leaving an
            # independent hot event and (when available) other native siblings.
            control, = normalize_claude_jsonl_records([_claude("Hot-only control", "hot-control")],
                                                     host=HOST, session_name=NAME)
            _, control_ids = await append_local([control])
            retained = [ids[subject]]
            if len(ids) > 1:
                retained.append(next(seq for seq in ids if seq != ids[subject]))
            def prune(conn):
                conn.executemany("DELETE FROM session_event_tail WHERE event_id=?", [(seq,) for seq in retained])
                conn.commit()
            await ledger.store.submit(prune)
            for seq in retained:
                assert await ledger.store.fetch_projected_session_event(STREAM, seq) is None
            assert (await ledger.store.fetch_projected_session_event(STREAM, control_ids[0]))["text"] == "Hot-only control"

        if placement == "A" and peer_send:
            internal = json.loads(stored[subject]["event_json"])
            old_view, = await ledger.store.project_session_events([{**internal, "daemon_seq": ids[subject]}])
            assert old_view["kind"] == "TELL"
            assert old_view["raw"]["input_provenance"] == provenance
            _assert_safe_event(old_view, fragments)

        if placement == "A" or (placement == "H" and peer_send):
            if placement == "A":
                reread_events = events
            else:
                reread_events = hot_copy
            reread, new_ids = await append_ready(reread_events)
            assert all(new > old for old, new in zip(ids, new_ids))
            await _check_returned_views(
                ledger, reread, new_ids,
                _expected_events(shape, subject_text, peer_wire, peer_send=peer_send,
                                 downgraded=peer_send or peer_wire is not None), fragments,
            )
            downgraded, downgraded_id = reread[subject], new_ids[subject]
        elif placement == "S":
            reread, new_ids = await append_ready([events[subject]])
            assert new_ids[0] > ids[subject]
            expected_subject = ("USER", subject_text)
            await _check_returned_views(ledger, reread, new_ids, [expected_subject], fragments)
            for seq in ids:
                if seq not in retained:
                    _assert_safe_event(await ledger.store.fetch_projected_session_event(STREAM, seq), fragments)
            downgraded, downgraded_id = reread[0], new_ids[0]

        if peer_send:
            new_internal = json.loads((await ledger.row(downgraded_id))["event_json"])
            unknown = {"kind": "unknown", "verified": False}
            assert await ledger.store.submit(lambda conn: input_origin(conn, new_internal, downgraded_id)) == unknown
            assert downgraded["raw"]["input_provenance"] == unknown
            assert not {"peer_wire_text", "peer_payload", "sender", "tell_id"} & downgraded["raw"].keys()

        receipt = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert (receipt["receipt_id"], receipt["attempts"], receipt["submission_confirmed"]) == (
            before["receipt_id"], before["attempts"], before["submission_confirmed"],
        )
        _assert_safe_event(receipt, fragments)
        assert len(ledger.tmux.pastes) == paste_count

    asyncio.run(run())


async def _history_reply(server, **fields):
    result = await server._on_request_stream_events({"stream_id": STREAM, "request_id": "page-read", **fields})
    return [json.loads(frame.payload) async for frame in result]


@pytest.mark.parametrize("media", ["attachment", "voice", "combined", "captionless", "multi-image"])
def test_materialized_public_rpc_and_inventory(ledger, media, monkeypatch):
    from main import assemble_server
    from send_metadata import normalize_send_meta
    import server as server_module

    async def run():
        session = await ledger.sessions.open(HOST, NAME, provider="claude", visibility="visible")
        generation = session["session_generation"]
        logical = "98a41206-4f3b-4f6a-a394-12ef1e4b9080"
        derived = {"protocol": "voice-v1", "logical_id": logical, "target": STREAM,
                   "generation": generation, "sequence": 1}
        packed = json.dumps([logical, STREAM, generation, 1], separators=(",", ":"))
        key = "voice-send-" + hashlib.sha256(packed.encode()).hexdigest()[:40]
        caption = "" if media == "captionless" else CAPTION
        prepared_media = "attachment" if media in {"captionless", "multi-image"} else media
        attachments = [VALID]
        if media == "multi-image":
            from test_send_semantics import PNG
            second_image = PNG + b"-second-public-fixture"
            digest = hashlib.sha256(second_image).hexdigest()
            ledger.comms.blob_store.blobs[digest] = second_image
            attachments = [VALID, {"key": digest, "mime": "image/png"}]
        msg, original, wire, _ = await prepare_send(
            ledger, prepared_media, key=key, caption=caption, session=session, attachments=attachments,
        )
        fragments = _private_fragments(prepared_media, wire, ledger)
        _assert_safe_event(original, fragments)
        record = _claude([_text(wire), _tool("rpc-tool", TOOL_TEXT + " Ω" * 1500)], "rpc-record")
        inputs = normalize_claude_jsonl_records([record], host=HOST, session_name=NAME)
        frames = []

        async def publish(frame):
            frames.append(json.loads(json.dumps(frame))["event"])

        ids = [await append_ingested_event(ledger.store, publish, event,
                                           sessions=ledger.sessions, recent_limit=100) for event in inputs]
        assert [event["daemon_seq"] for event in frames] == ids
        assert [event["kind"] for event in frames] == ["USER", "TOOL_RESULT"]
        assert frames[0]["text"] == caption and frames[1]["text"] == TOOL_TEXT + " Ω" * 1500
        for frame in frames:
            _assert_safe_event(frame, fragments)
        if prepared_media != "voice":
            assert frames[0]["attachments"] == attachments
        if prepared_media in {"voice", "combined"}:
            assert frames[0]["meta"] == normalize_send_meta(FIXTURE)
        # The server sends tool text once; everything else is the stored public view.
        assert frames[1]["raw"]["tool_content"] == frames[1]["text"]
        sent = [{**frame, "raw": {key: value for key, value in frame["raw"].items() if key != "tool_content"}}
                for frame in frames]

        def make_server():
            fixture = assemble_server(store=ledger.store, sessions=ledger.sessions, comms=ledger.comms)
            fixture.inventory_ready.set()
            return fixture

        async def check_reads(fixture):
            inspect = json.loads(json.dumps(await fixture._on_inspect_stream({"stream_id": STREAM})))
            assert inspect["recent_events"] == sent
            inventory = json.loads(json.dumps(await fixture._on_list_sessions({})))
            current, = [row for row in inventory["active"] if row["stream_id"] == STREAM]
            if caption:
                assert current["last_text"] == caption and current["last_kind"] == "USER"
            for returned in (inspect, inventory):
                _assert_safe_event(returned, fragments)
            ordinary = {"to_stream_id": STREAM, "request_id": key}
            reply = await fixture._on_send_receipt_get(ordinary)
            assert reply == await fixture._on_send_receipt_get({**ordinary, "original_request": derived})
            receipt, = json.loads(json.dumps(reply))["receipts"]
            assert (receipt["receipt_id"], receipt["attempts"], receipt["submission_confirmed"]) == (
                original["receipt_id"], 1, True,
            )
            _assert_safe_event(receipt, fragments)
            return receipt

        fixture = make_server()
        before = await check_reads(fixture)
        direct, = await _history_reply(fixture)
        assert direct["type"] == "request_stream_events.ok" and direct["events"] == sent
        point = await ledger.store.fetch_projected_session_event(STREAM, ids[1])
        assert point == frames[1]
        with monkeypatch.context() as patch:
            patch.setattr(server_module, "STREAM_EVENTS_FRAME_BUDGET_BYTES", 2400)
            chunks = await _history_reply(fixture, chunk_limit=1)
        assert chunks[-1]["complete"] is True
        assert chunks[-1]["type"] == "request_stream_events.ok" and not chunks[-1]["events"]
        assert all(chunk["type"] == "request_stream_events.chunk" for chunk in chunks[:-1])
        returned = sorted((event for chunk in chunks for event in chunk["events"]),
                          key=lambda event: event["daemon_seq"])
        assert [event["daemon_seq"] for event in returned] == ids
        assert returned[0] == sent[0]
        assert returned[1]["text"].startswith(TOOL_TEXT) and "[Event truncated" in returned[1]["text"]
        _assert_safe_event(chunks, fragments)

        stored = [await ledger.row(seq) for seq in ids]
        ledger.reopen()
        await ledger.sessions.refresh()
        fixture = make_server()
        assert await check_reads(fixture) == before
        rotated = {**msg, "request_id": "send-projection-replay"}
        for replay in (msg, rotated):
            result = await ledger.comms.send(replay)
            assert result["receipt_id"] == original["receipt_id"] and result["submission_confirmed"]
            _assert_safe_event(result, fragments)
        alias = await fixture._on_send_receipt_get({"to_stream_id": STREAM, "request_id": rotated["request_id"]})
        alias_snapshot, = alias["receipts"]
        assert alias_snapshot["request_id"] == rotated["request_id"]
        alias_row = await ledger.store.submit(lambda conn: conn.execute(
            "SELECT receipt_id,meta_json FROM v2_send_receipts WHERE to_stream_id=? AND request_id=?",
            (STREAM, rotated["request_id"]),
        ).fetchone())
        assert alias_snapshot["receipt_id"] == alias_row["receipt_id"]
        assert json.loads(alias_row["meta_json"])["_replay_source"] == [key, original["receipt_id"]]
        assert alias_snapshot["submission_confirmed"] and alias_snapshot["attempts"] == 1
        _assert_safe_event(alias, fragments)
        assert [await ledger.row(seq) for seq in ids] == stored
        assert len(ledger.tmux.pastes) == 1

    asyncio.run(run())


@pytest.mark.parametrize("media", ["attachment", "voice"])
def test_materialized_recovery_reads_original_lifecycle_without_stamp(ledger, media, monkeypatch):
    from main import assemble_server
    import satellite
    from test_satellite_recovery import NATIVE, OLD, TARGET, _Wire, _append, _record

    monkeypatch.setattr(satellite, "DEFAULT_CHAT_CHECKPOINT_PATH", str(ledger.path / "chat.json"), raising=False)

    async def run():
        path = ledger.path / "transcript.jsonl"
        initial = _record("initial checkpoint", "claude")
        initial["timestamp"] = iso_now()
        _append(path, initial)
        panes = {NAME: satellite._DiscoveredPane(NAME, "claude", str(path), pane_pid=7001)}
        original = await ledger.sessions.open(HOST, NAME, provider="claude", pane_pid="7001", visibility="visible")
        generation = original["session_generation"]

        def source(sha):
            sat = satellite.Satellite(satellite.SatelliteConfig(
                host=HOST, checkout=str(ledger.path), no_autoupdate=True,
                push_secret="shared", host_secret="host-secret", held_span_path=str(ledger.path / "held.json"),
            ))
            sat.sha = sha
            return sat

        async def sink():
            from event_push import EventPush
            broadcasts = []

            async def broadcast(frame):
                broadcasts.append(frame)

            async def secret():
                return "shared"

            push = EventPush(ledger.store, broadcast, None, recent_limit=100,
                             host_secrets={HOST: "host-secret"})
            push._secret = secret
            return push, broadcasts

        await ledger.store.put("event_push.target_sha", OLD)
        sat = source(OLD)
        push, broadcasts = await sink()
        sat._usage_fences = {STREAM: (await push._usage_fences(HOST))[0]}
        events, hashes, _ = sat._collect(panes)
        transport = _Wire(push)
        ack = await sat._push(transport, events, hashes)
        assert ack["inserted"] == 1
        sat._apply_ack(ack, hashes)

        _, sent, wire, _ = await prepare_send(ledger, media, session=original)
        fragments = _private_fragments(media, wire, ledger)
        pending = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert pending["receipt_id"] == sent["receipt_id"] and not pending["submission_confirmed"]
        record = _claude([_tool("recovery-tool", TOOL_TEXT), _text(wire)], "recovered-old-record")
        record["sessionId"] = NATIVE
        _append(path, record)
        events, hashes, _ = sat._collect(panes)
        await ledger.store.put("event_push.target_sha", TARGET)
        denied = await sat._push(transport, events, hashes)
        assert denied["error"] == "satellite_version_mismatch"
        sat._apply_ack(denied, hashes)
        await ledger.store.mark_closed(HOST, NAME, closed_at=iso_now(), pane_status="pane_dead",
                                       expected_generation=generation)
        current = await ledger.store.open_session(HOST, NAME, provider="claude", pane_pid="7001")
        assert current["session_generation"] != generation
        ledger.reopen()
        await ledger.sessions.refresh()

        sat = source(TARGET)
        push, broadcasts = await sink()
        transport = _Wire(push)
        events, hashes, _ = sat._collect({})
        ack = await sat._push(transport, events, hashes)
        assert ack["type"] == "event.push.ok" and ack["inserted"] == 2
        assert not [frame for frame in broadcasts if frame["type"] == "chat.event"]
        sat._apply_ack(ack, hashes)
        assert (await sat._push(transport, events, hashes))["inserted"] == 0
        assert await ledger.store.fetch_session_event_tail(STREAM, limit=100) == []

        fixture = assemble_server(store=ledger.store, sessions=ledger.sessions, comms=ledger.comms)
        page, = await _history_reply(fixture, generation=generation, _auth_context={"operator_authenticated": True})
        assert page["session_generation"] == generation
        assert [(event["kind"], event["text"]) for event in page["events"]] == [
            ("USER", "initial checkpoint"), ("TOOL_RESULT", TOOL_TEXT), ("USER", CAPTION),
        ]
        for presented in page["events"][-2:]:
            _assert_safe_event(presented, fragments)
            retained = await ledger.row(presented["daemon_seq"])
            internal = json.loads(retained["event_json"])
            assert internal.get("receipt_id") is None and "_materialized_send_display" not in internal
            assert wire in tuple(_decoded_strings(internal))
            assert retained["session_created_at"] == original["created_at"]
        assert len(ledger.tmux.pastes) == 1

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["ordinary", "unavailable", "over-budget", "rival"])
def test_projection_uncertainty_keeps_independent_tool_data(ledger, boundary, monkeypatch):
    import store as store_module

    async def run():
        _, original, wire, _ = await prepare_send(ledger, "attachment")
        fragments = _private_fragments("attachment", wire, ledger)
        # The normalized TOOL_RESULT has no USER row to inspect, no provider
        # UUID, and a whole-source copy even though the tool comes first.
        user_text = wire if boundary != "ordinary" else wire.replace(CAPTION, "Unrelated public caption")
        tool, user = normalize_claude_jsonl_records(
            [_claude([_tool("unchanged-tool", TOOL_TEXT), _text(user_text)], None)],
            host=HOST, session_name=NAME,
        )
        user["_materialized_send_display"] = True
        before = deepcopy([tool, user])
        if boundary == "over-budget":
            monkeypatch.setattr(store_module, "_PRESENTATION_MATCH_LIMIT", 1)
        elif boundary == "unavailable":
            original_history = store_module.history_query

            def unavailable(conn, sql, parameters=(), **kw):
                if "wire_digest=?" in sql:
                    raise store_module.RetentionError("fixture archive unavailable for private lookup")
                return original_history(conn, sql, parameters, **kw)

            monkeypatch.setattr(store_module, "history_query", unavailable)
        elif boundary == "rival":
            await ledger.store.append_send_receipt(
                to_stream_id=STREAM, request_id="send-other-owner", receipt_id="receipt-other-owner",
                state="accepted", delivery="accepted", submission_confirmed=False,
                wire_text=wire, display_text="Incompatible caption", attachments=[VALID],
            )
        tool_view, = await ledger.store.project_session_events([tool])
        user_view, = await ledger.store.project_session_events([user])
        assert [tool, user] == before
        assert (tool_view["kind"], tool_view["text"], tool_view["raw"]["tool_use_id"]) == (
            "TOOL_RESULT", TOOL_TEXT, "unchanged-tool",
        )
        assert await ledger.store.project_session_events([tool, user]) == [tool_view, user_view]
        for public in (tool_view, user_view):
            assert "_materialized_send_display" not in public and "receipt_id" not in public
            if boundary != "ordinary":
                _assert_safe_event(public, fragments)
                assert "source_record" not in public["raw"]
        assert user_view["text"] == (user_text if boundary == "ordinary" else "")
        receipt = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert receipt["receipt_id"] == original["receipt_id"] and not receipt["submission_confirmed"]
        assert len(ledger.tmux.pastes) == 1

    asyncio.run(run())


def test_materialized_projection_is_independent_of_staging_location(tmp_path, monkeypatch):
    import comms as comms_module
    from test_send_user_occurrence import Ledger

    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.015)

    async def observe(path):
        path.mkdir()
        world = Ledger(path)
        try:
            _, _, wire, _ = await prepare_send(world, "attachment")
            fragments = _private_fragments("attachment", wire, world)
            record = _claude([_tool("safe-tool", TOOL_TEXT), _text(wire)], "same-provider-id")
            record["timestamp"] = "2026-12-07T00:00:00Z"
            tool, user = normalize_claude_jsonl_records([record], host=HOST, session_name=NAME)
            tool["more_aliases"] = {"unfamiliar": [{wire: fragments[1]}]}
            tool["raw"].update(new_alias={"content": [wire, {"path": fragments[1]}]}, tool_use_id=fragments[1])
            future = {**tool, "kind": "PROVIDER_EXTENSION"}
            inputs = [tool, user, future]
            before = deepcopy(inputs)
            first = await world.store.project_session_events(inputs)
            assert inputs == before and first == await world.store.project_session_events(inputs)
            assert [event["text"] for event in first] == [TOOL_TEXT, CAPTION, ""]
            assert first[0]["raw"]["tool_use_id"] == "safe-tool"
            _assert_safe_event(first, fragments)
            return first, wire
        finally:
            world.store.stop()

    async def run():
        short, short_wire = await observe(tmp_path / "variant-a")
        long, long_wire = await observe(tmp_path / "longer-variant-b-unicode-β")
        assert short_wire != long_wire
        assert short == long

    asyncio.run(run())


def test_incomplete_materialization_lookup_omits_mixed_tool_payload(ledger, monkeypatch):
    import store as store_module

    async def run():
        staged = ledger.path / "private-β" / "attachments"
        ledger.comms.attachment_materializer.root = staged
        _, sent, wire, _ = await prepare_send(ledger, "attachment")
        assert str(staged) in wire
        record = _claude([
            _tool("mixed-tool", {"echo": str(staged)}),
            _text(wire),
            _tool("safe-tool", TOOL_TEXT),
        ], "uncertain-materialization")
        inputs = normalize_claude_jsonl_records([record], host=HOST, session_name=NAME)
        assert r"\u03b2" in inputs[0]["text"]
        monkeypatch.setattr(store_module, "_PRESENTATION_MATCH_LIMIT", 1)
        mixed, user, safe = await ledger.store.project_session_events(inputs)
        assert (mixed["text"], mixed["raw"]["tool_use_id"]) == ("", "mixed-tool")
        assert (safe["text"], safe["raw"]["tool_use_id"]) == (TOOL_TEXT, "safe-tool")
        assert user["text"] == "" and "receipt_id" not in user
        _assert_safe_event([mixed, user, safe], (wire, str(staged), json.dumps(str(staged))[1:-1]))
        receipt = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert receipt["receipt_id"] == sent["receipt_id"] and not receipt["submission_confirmed"]
        assert len(ledger.tmux.pastes) == 1

    asyncio.run(run())


@pytest.mark.parametrize("media", ["voice", "combined"])
@pytest.mark.parametrize("placement", ["H", "A", "S"])
def test_admitted_voice_metadata_survives_reread(ledger, media, placement):
    from send_metadata import normalize_send_meta

    async def run():
        _, send, wire, _ = await prepare_send(ledger, media)
        inputs, kinds = normalized_events("G1", wire, uid="voice-metadata-parity")
        assert kinds == ["USER"]
        event, = inputs
        fragments = _private_fragments(media, wire, ledger)
        frames = []

        async def publish(frame):
            if frame["type"] == "chat.event":
                frames.append(json.loads(json.dumps(frame))["event"])

        async def append(original):
            return await append_ingested_event(ledger.store, publish, original, recent_limit=100)

        async def observe(seq, broadcast):
            point = await ledger.store.fetch_projected_session_event(STREAM, seq)
            tail = await ledger.store.fetch_session_event_tail(STREAM, limit=100)
            views = {"broadcast": broadcast, "point": point, "tail": tail[-1]}
            for view in views.values():
                assert (view["daemon_seq"], view["kind"], view["text"]) == (seq, "USER", CAPTION)
                assert view.get("attachments", []) == ([VALID] if media == "combined" else [])
                _assert_safe_event(view, fragments)
            return {route: (view.get("meta") or {}).get("voice") for route, view in views.items()}

        original_id = await append(event)
        first, = frames
        admitted = normalize_send_meta(FIXTURE)["voice"]
        assert first["meta"]["voice"] == admitted
        expected = {route: admitted for route in ("broadcast", "point", "tail")}
        assert await observe(original_id, first) == expected
        stored = await ledger.row(original_id)
        before = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert (before["receipt_id"], before["attempts"], before["submission_confirmed"]) == (
            send["receipt_id"], 1, True,
        )

        if placement != "H":
            rows = await ledger.archive(original_id, prune=placement == "A")
            assert rows == [stored]
        ledger.reopen()
        after_reopen = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert after_reopen == before

        if placement == "H":
            assert await ledger.row(original_id) == stored
            assert await append(event) is None and frames == [first]
            assert await observe(original_id, first) == expected
        else:
            if placement == "S":
                assert await observe(original_id, first) == expected
                neighbor, = normalize_claude_jsonl_records([
                    _claude([_tool("voice-metadata-neighbor", TOOL_TEXT)], "voice-metadata-neighbor")
                ], host=HOST, session_name=NAME)
                neighbor_id = await append(neighbor)

                def prune_original(conn):
                    with conn:
                        conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (original_id,))

                await ledger.store.submit(prune_original)
                assert (await ledger.store.fetch_projected_session_event(STREAM, neighbor_id))["text"] == TOOL_TEXT
            else:
                assert not await ledger.store.fetch_session_event_tail(STREAM, limit=100)
            assert await ledger.store.fetch_projected_session_event(STREAM, original_id) is None
            reread_id = await append(event)
            assert reread_id > original_id
            assert await observe(reread_id, frames[-1]) == expected

        assert await ledger.store.get_send_receipt(STREAM, REQUEST) == before
        assert len(ledger.tmux.pastes) == 1

    asyncio.run(run())
