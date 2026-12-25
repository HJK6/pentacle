"""Ordinary USER proof at the real append, archive, reopen and receipt boundaries."""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from unittest.mock import AsyncMock, patch

import pytest

import comms as comms_module
from claude_jsonl_norm import normalize_claude_jsonl_record
from ingest import _identity_key, append_ingested_event
from store import Store, physical_send_user_occurrence
from test_peer_message_provenance import PEER, PEER_AUTH
from test_send_receipt_late_proof import _copy_to_archive
from test_send_replay_identity import HOST, NAME, STREAM, _message, _user
from test_send_semantics import _new_comms, _open
from test_send_transcript_proof import SilentTmux, bare_ingest
from v2_runtime import iso_now

REQUEST = "send-original"


async def discard(_frame):
    pass


class Ledger:
    def __init__(self, path):
        self.path = path
        self.tmux = SilentTmux()
        with patch("test_send_semantics.Store", lambda _: Store(str(path / "sessions.db"))):
            self.comms, self.store, self.sessions = _new_comms(self.tmux, path)

    async def pending(self, request=REQUEST):
        result = await self.comms.send(_message(request, optimistic=request))
        assert result["delivery"] == "committed_pending_proof" and result["attempts"] == 1
        return result["receipt_id"]

    async def ingest(self, event, *, hold=False):
        if hold:
            with patch.object(self.store, "_reconcile_ingested_tell", AsyncMock()):
                return await append_ingested_event(self.store, discard, event, recent_limit=100)
        return await append_ingested_event(self.store, discard, event, recent_limit=100)

    async def row(self, event_id):
        return await self.store.submit(lambda conn: dict(conn.execute(
            "SELECT * FROM session_event_tail WHERE event_id=?", (event_id,),
        ).fetchone()))

    async def archive(self, *event_ids, prune=True):
        rows = [await self.row(event_id) for event_id in event_ids]
        for row in rows:
            _copy_to_archive(self.path, row)
        if prune:
            def delete(conn):
                with conn:
                    conn.executemany("DELETE FROM session_event_tail WHERE event_id=?",
                                     ((event_id,) for event_id in event_ids))
            await self.store.submit(delete)
        return rows

    def reopen(self):
        self.store.stop()
        self.store = Store(str(self.path / "sessions.db"))
        self.store.start()
        self.comms.store = self.store
        self.comms.spawnctl.store = self.store
        self.sessions.store = self.store

    async def receipt(self, receipt_id, landed, *, request=REQUEST, pastes=1, landed_rows=None):
        plain = await self.store.get_send_receipt(STREAM, request)
        assert (plain["receipt_id"], plain["submission_confirmed"], plain["attempts"]) == (receipt_id, landed, 1), plain
        assert plain["delivery"] == ("landed" if landed else "committed_pending_proof"), plain
        outcomes = await self.store.submit(lambda c: c.execute(
            "SELECT count(*) FROM v2_send_receipts WHERE receipt_id=? AND state='landed'", (receipt_id,),
        ).fetchone()[0])
        assert outcomes == (int(landed) if landed_rows is None else landed_rows)
        assert (await self.store.get_send_receipt(STREAM, request)) == plain
        replay = await self.comms.send(_message(request, optimistic=request))
        assert replay["receipt_id"] == receipt_id and replay["submission_confirmed"] is landed
        assert len(self.tmux.pastes) == pastes


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.015)
    world = Ledger(tmp_path)
    yield world
    world.store.stop()


def native(receipt, *, uuid="provider-record", index=0, request=REQUEST, stamp=True):
    keys = {"request_id": request, "receipt_id": receipt} if stamp else {}
    event = _user("same caption", **keys)
    event["raw"].update(jsonl_record_uuid=uuid, jsonl_event_index=index)
    return event


@pytest.mark.parametrize("placement", ["hot", "archive", "split"], ids=["H", "A", "S"])
@pytest.mark.parametrize("history", ["single", "replay", "distinct"], ids=["1", "2", "3"])
def test_placement(ledger, placement, history):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        first = native(receipt)
        ids = [await ledger.ingest(first, hold=True)]
        assert ids[0]
        if history == "distinct" and placement != "split":
            ids.append(await ledger.ingest(native(receipt, uuid="distinct-record"), hold=True))
        if history == "replay" and placement == "archive":
            assert await ledger.ingest(first, hold=True) is None
        if placement != "hot":
            prune = placement == "archive" or history != "single"
            archived = await ledger.archive(*ids, prune=prune)
        ledger.reopen()
        if placement == "split" and history != "single":
            event = first if history == "replay" else native(receipt, uuid="distinct-record")
            copied = await ledger.ingest(event)
            assert copied and copied != ids[0]
            assert ((await ledger.row(copied))["identity"] == archived[0]["identity"]) is (history == "replay")
        elif placement == "hot" and history == "replay":
            assert await ledger.ingest(first) is None
        else:
            if placement == "archive":
                assert await ledger.store.fetch_session_event_watermark(STREAM) == 0
            await ledger.store._reconcile_ingested_tell(first)
        await ledger.receipt(receipt, history != "distinct")

    asyncio.run(run())


def changed_row(row, event, *, event_id=None):
    payload = json.dumps(event, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return {**row, "event_id": event_id or row["event_id"], "event_json": payload,
            "event_key": hashlib.sha256(payload.encode()).hexdigest()}


async def different_owner(ledger):
    owner = {"request_id": "send-foreign", "receipt_id": "receipt-foreign"}
    claim = await ledger.store.claim_or_coalesce_send(
        **owner, to_stream_id=STREAM, wire_text="same caption", display_text="same caption",
        attachments=[], optimistic_id="different-owner", window_floor="",
    )
    assert not claim["coalesced"]
    return owner


@pytest.mark.parametrize("variant", ["replay", "pre-claim", "fresh"])
def test_b1_earlier_occurrence_does_not_cross_watermark(ledger, monkeypatch, variant):
    import store as store_module

    async def run():
        await _open(ledger.comms, ledger.sessions)
        earlier = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
        claim_at = (earlier + timedelta(seconds=1)).isoformat()
        fresh_at = (earlier + timedelta(seconds=2)).isoformat()
        raw = {**native(None, stamp=False), "timestamp": earlier.isoformat()}
        first = await ledger.ingest(raw, hold=True)
        monkeypatch.setattr(store_module, "iso_now", lambda: claim_at)
        receipt = await ledger.pending()
        proof_row = await ledger.store.submit(lambda conn: conn.execute(
            "SELECT json_extract(meta_json, '$._input_proof.proof_watermark') AS watermark "
            "FROM v2_send_receipts WHERE request_id=? ORDER BY rowid DESC LIMIT 1", (REQUEST,),
        ).fetchone())
        assert proof_row["watermark"] == first
        await ledger.archive(first)
        ledger.reopen()
        replay = {**raw, "request_id": REQUEST, "receipt_id": receipt}
        assert await ledger.ingest(replay) > first
        assert not (await ledger.store.get_send_receipt(STREAM, REQUEST))["submission_confirmed"]
        if variant != "replay":
            timestamp = fresh_at if variant == "fresh" else earlier.isoformat()
            event = {**native(receipt, uuid="fresh"), "timestamp": timestamp}
            assert await ledger.ingest(event) > first
        await ledger.receipt(receipt, variant == "fresh")
    asyncio.run(run())


@pytest.mark.parametrize("same_id", [False, True])
def test_b2_conflicting_local_id_or_physical_stamp(ledger, same_id):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        event = native(receipt)
        first = await ledger.ingest(event, hold=True)
        row = await ledger.row(first)
        owner = await different_owner(ledger)
        foreign = {**json.loads(row["event_json"]), **owner}
        if same_id:
            _copy_to_archive(ledger.path, changed_row(row, foreign))
            await ledger.store._reconcile_ingested_tell(event)
        else:
            await ledger.archive(first)
            ledger.reopen()
            assert await ledger.ingest({**event, **owner})
        await ledger.receipt(receipt, False)
    asyncio.run(run())


@pytest.mark.parametrize("different", [False, True])
def test_b3_uuidless_fallback_discriminator(ledger, different):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        event = {**native(receipt), "raw": {"message_id": "native-message", "jsonl_event_index": 0}}
        first = await ledger.ingest(event, hold=True)
        await ledger.archive(first)
        ledger.reopen()
        other = {**event, "raw": {**event["raw"], "message_id": "other-message"}} if different else event
        assert (_identity_key(event) != _identity_key(other)) is different
        assert await ledger.ingest(other)
        await ledger.receipt(receipt, not different)
    asyncio.run(run())


def test_b4_uuid_with_two_indices(ledger):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        assert await ledger.ingest(native(receipt, index=0), hold=True)
        assert await ledger.ingest(native(receipt, index=1))
        await ledger.receipt(receipt, False)
    asyncio.run(run())


@pytest.mark.parametrize("variant", ["same", "distinct", "rival"])
def test_b5_foreground_waiter_and_final_append(ledger, monkeypatch, variant):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        if variant == "rival":
            await ledger.pending("send-rival")
        pump = bare_ingest(ledger.sessions)
        ledger.comms.ingest, ledger.comms.proof_wake, ledger.comms.queue_map = pump, pump.proof_wake, pump.queue_map
        paste = ledger.tmux.paste
        observed = []

        async def native_echo(name, wire, *, on_enter=None):
            await paste(name, wire, on_enter=on_enter)
            read = await ledger.store.get_send_receipt(STREAM, REQUEST)
            event = native(read["receipt_id"])
            first = await ledger.ingest(event, hold=True)
            await ledger.archive(first)
            later = native(read["receipt_id"], uuid="distinct") if variant == "distinct" else event
            observed.append((first, await ledger.ingest(later, hold=True)))

        monkeypatch.setattr(ledger.tmux, "paste", native_echo)
        result = await ledger.comms.send(_message(REQUEST, optimistic=REQUEST))
        assert observed and observed[0][0] != observed[0][1]
        assert result["submission_confirmed"] is (variant == "same"), result
        await ledger.receipt(result["receipt_id"], variant == "same", pastes=2 if variant == "rival" else 1)
    asyncio.run(run())


@pytest.mark.parametrize("variant", ["agree", "foreign", "missing"])
def test_b6_persisted_anchor_remains_the_locator(ledger, variant):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        event = native(receipt)
        first = await ledger.ingest(event)
        assert (await ledger.store.get_send_receipt(STREAM, REQUEST))["submission_confirmed"]
        await ledger.archive(first)
        if variant == "missing":
            with sqlite3.connect(ledger.path / "sessions_archive.db") as conn:
                conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (first,))
        ledger.reopen()
        if variant == "foreign":
            event = {**event, **await different_owner(ledger)}
        assert await ledger.ingest(event, hold=True) != first
        await ledger.receipt(receipt, variant == "agree", landed_rows=1)
    asyncio.run(run())


def test_b7_prior_birth_copy_cannot_prove_new_send(ledger):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        earlier = await ledger.ingest(native(None, stamp=False), hold=True)
        await ledger.archive(earlier)
        await ledger.store.open_session(HOST, NAME, provider="claude", created_at="2026-12-07T09:00:00Z",
                                        session_generation="replacement-lifecycle")
        await ledger.sessions.refresh()
        receipt = await ledger.pending()
        await ledger.ingest(native(receipt))
        await ledger.receipt(receipt, False)
    asyncio.run(run())


@pytest.mark.parametrize("stamped", [True, False], ids=["B8", "B9"])
def test_b8_b9_landed_provider_replay_preserves_original_anchor(ledger, stamped):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        event = native(receipt, stamp=stamped)
        first = await ledger.ingest(event)
        old = (await ledger.archive(first))[0]
        assert json.loads(old["event_json"])["receipt_id"] == receipt
        ledger.reopen()
        new_id = await ledger.ingest(event)
        assert new_id and new_id != first
        new = await ledger.row(new_id)
        assert new["identity"] == old["identity"] and new["event_key"] != old["event_key"]
        payload = json.loads(new["event_json"])
        if stamped:
            assert payload["receipt_state"] == "landed"
        else:
            assert "receipt_id" not in payload
        await ledger.receipt(receipt, True)
    asyncio.run(run())


@pytest.mark.parametrize("variant", ["projection", "stamp", "generation", "wire"])
def test_b10_archive_only_representation_agreement(ledger, variant):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        event = native(receipt)
        first = await ledger.ingest(event, hold=True)
        row = (await ledger.archive(first))[0]
        changes = {
            "projection": {"receipt_state": "landed", "attachment_count": 7},
            "stamp": await different_owner(ledger) if variant == "stamp" else {},
            "generation": {"session_generation": "earlier-generation"},
            "wire": {"text": "different wire"},
        }
        projection = {**json.loads(row["event_json"]), **changes[variant]}
        _copy_to_archive(ledger.path, changed_row(row, projection, event_id=first + 1))
        ledger.reopen()
        assert await ledger.store.fetch_session_event_watermark(STREAM) == 0
        await ledger.store._reconcile_ingested_tell(event)
        await ledger.receipt(receipt, variant == "projection")
    asyncio.run(run())


@pytest.mark.parametrize("valid_caption", [True, False])
def test_b10_projected_attachment_copy_preserves_original_wire(ledger, valid_caption):
    from test_send_idempotency_dedupe import VALID

    async def run():
        await _open(ledger.comms, ledger.sessions)
        result = await ledger.comms.send({**_message(REQUEST, optimistic=REQUEST), "attachments": [VALID]})
        receipt = result["receipt_id"]
        assert result["delivery"] == "committed_pending_proof" and result["attempts"] == 1
        wire = ledger.tmux.pastes[0]
        event = {**native(receipt), "text": wire}
        first = await ledger.ingest(event, hold=True)
        row = (await ledger.archive(first))[0]
        projected = json.loads(row["event_json"])
        assert projected["text"] == "same caption" and projected["provider_text_digest"]
        if valid_caption:
            # This representation kept the original wire instead of projecting it.
            other = {**projected, "text": wire}
            other.pop("provider_text_digest")
        else:
            other = {**projected, "text": "different caption"}
        _copy_to_archive(ledger.path, changed_row(row, other, event_id=first + 1))
        ledger.reopen()
        assert await ledger.store.fetch_session_event_watermark(STREAM) == 0
        await ledger.store._reconcile_ingested_tell(event)
        plain = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert (plain["receipt_id"], plain["submission_confirmed"], plain["attempts"]) == (receipt, valid_caption, 1)
        replay = await ledger.comms.send({**_message(REQUEST, optimistic=REQUEST), "attachments": [VALID]})
        assert replay["receipt_id"] == receipt and replay["submission_confirmed"] is valid_caption
        assert len(ledger.tmux.pastes) == 1
    asyncio.run(run())


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
@pytest.mark.parametrize("wire_copy", ["contradictory", "matching", "projection"])
def test_b10_explicit_wire_cannot_be_overridden_by_projection(ledger, bound, wire_copy):
    from test_send_idempotency_dedupe import VALID

    async def run():
        await _open(ledger.comms, ledger.sessions)
        message = {**_message(REQUEST, optimistic=REQUEST), "attachments": [VALID]}
        original = await ledger.comms.send(message)
        receipt = original["receipt_id"]
        assert original["attempts"] == 1 and original["delivery"] == "committed_pending_proof"
        wire = ledger.tmux.pastes[0]
        event = {**native(receipt), "text": wire}
        first = await ledger.ingest(event, hold=not bound)
        initial = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert initial["submission_confirmed"] is bound
        row = (await ledger.archive(first))[0]
        projected = json.loads(row["event_json"])
        assert projected["text"] == "same caption" and projected["provider_text_digest"]
        copy = {**projected, "raw": dict(projected["raw"]), "attachment_count": 2}
        if wire_copy != "projection":
            copy["raw"]["peer_wire_text"] = wire if wire_copy == "matching" else "unrelated input"
        _copy_to_archive(ledger.path, changed_row(row, copy, event_id=first + 1))
        ledger.reopen()
        assert await ledger.store.fetch_session_event_watermark(STREAM) == 0
        if not bound:
            await ledger.store._reconcile_ingested_tell(event)
        plain = await ledger.store.get_send_receipt(STREAM, REQUEST)
        replay = await ledger.comms.send(message)
        assert len(ledger.tmux.pastes) == 1
        assert plain["receipt_id"] == replay["receipt_id"] == receipt
        assert plain["attempts"] == 1
        assert plain["submission_confirmed"] is replay["submission_confirmed"] is (wire_copy != "contradictory")
    asyncio.run(run())


@pytest.mark.parametrize("variant", ["archive", "pre-claim", "lookalike"])
def test_attachment_projection_is_independent_of_proof_ownership(ledger, variant):
    from test_send_idempotency_dedupe import VALID

    async def run():
        await _open(ledger.comms, ledger.sessions)
        message = {**_message(REQUEST, optimistic=REQUEST), "attachments": [VALID]}
        result = await ledger.comms.send(message)
        receipt = result["receipt_id"]
        assert result["delivery"] == "committed_pending_proof"
        wire = ledger.tmux.pastes[0]
        event = {**native(receipt, stamp=False), "text": wire}
        event["raw"]["provider_content"] = wire
        broadcasts = []

        async def record(frame):
            broadcasts.append(frame["event"])

        if variant == "archive":
            first = await append_ingested_event(ledger.store, record, event, recent_limit=100)
            assert broadcasts[-1]["receipt_id"] == receipt
            await ledger.archive(first)
            ledger.reopen()
        elif variant == "pre-claim":
            event["timestamp"] = "2026-01-01T00:00:00Z"
        else:
            event["text"] = wire.replace("same caption", "unrelated user message")
            event["raw"]["provider_content"] = event["text"]
        await append_ingested_event(ledger.store, record, event, recent_limit=100)
        history = (await ledger.store.fetch_session_event_tail(STREAM, limit=10))[-1]
        for view in (broadcasts[-1], history):
            assert "receipt_id" not in view
            assert view["text"] == (event["text"] if variant == "lookalike" else "same caption")
            if variant != "lookalike":
                assert wire not in json.dumps(view)
            if variant == "archive":
                assert view["attachments"] == [VALID]
            else:
                assert not view.get("attachments")
        plain = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert (plain["receipt_id"], plain["submission_confirmed"], plain["attempts"]) == (
            receipt, variant == "archive", 1)
        assert len(ledger.tmux.pastes) == 1

    asyncio.run(run())


@pytest.mark.parametrize("variant", ["current-stamped", "pre-claim-partial", "current-unstamped"])
def test_output_trigger_reconciles_only_eligible_retained_user(ledger, variant):
    async def run():
        eligible = variant == "current-stamped"
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        event = native(receipt)
        unrelated = native(receipt, uuid="other-user", stamp=variant != "current-unstamped")
        if variant != "current-unstamped":
            unrelated["timestamp"] = "2026-01-01T00:00:00Z"
            unrelated.pop("receipt_id")
        with patch.object(ledger.store, "_reconcile_ingested_tell", AsyncMock()):
            other_id = await ledger.store.append_session_event(
                STREAM, unrelated, identity=_identity_key(unrelated), limit=100)
            first = await ledger.store.append_session_event(
                STREAM, event, identity=_identity_key(event), limit=100) if eligible else None
        assert other_id and (first is None or first > other_id)
        assert not (await ledger.store.get_send_receipt(STREAM, REQUEST))["submission_confirmed"]
        ledger.reopen()
        assert await ledger.ingest({**event, "kind": "ASSIST_TEXT", "text": "quoted: same caption"})
        bound = await ledger.store.submit(lambda c: c.execute(
            "SELECT json_extract(meta_json, '$._input_proof.proof_event_id') "
            "FROM v2_send_receipts WHERE request_id=? ORDER BY rowid DESC LIMIT 1", (REQUEST,),
        ).fetchone()[0])
        assert bound == (first if eligible else None)
        await ledger.receipt(receipt, eligible)

    asyncio.run(run())


@pytest.mark.parametrize("media", ["attachment", "voice"])
def test_normalized_materialized_send_projects_safe_raw_after_archive(ledger, media):
    from claude_jsonl_norm import normalize_claude_jsonl_records
    from test_send_idempotency_dedupe import VALID
    from test_voice_context import FIXTURE
    from v2_runtime import iso_now

    async def run():
        await _open(ledger.comms, ledger.sessions)
        message = _message(REQUEST, optimistic=REQUEST)
        if media == "attachment":
            message["attachments"] = [VALID]
        else:
            message["meta"] = FIXTURE
        original = await ledger.comms.send(message)
        wire, = ledger.tmux.pastes
        body = f'<pasted_content id="bd91">\n{wire}\n</pasted_content id="bd91">'
        event, = normalize_claude_jsonl_records([{"type": "user", "uuid": "materialized-input",
            "timestamp": iso_now(), "message": {"content": body}}], host=HOST, session_name=NAME)
        broadcasts = []

        async def record(frame):
            broadcasts.append(frame["event"])

        for reread in (False, True):
            seq = await append_ingested_event(ledger.store, record, event, recent_limit=100)
            stored = json.loads((await ledger.row(seq))["event_json"])
            assert stored["raw"]["source_record"]["message"]["content"] == body
            history = (await ledger.store.fetch_session_event_tail(STREAM, limit=10))[-1]
            # Also project a retained representation written before the display marker existed.
            stored.pop("_materialized_send_display", None)
            old_view, = await ledger.store.project_session_events([{**stored, "daemon_seq": seq}])
            for view in (broadcasts[-1], history, old_view):
                assert view["text"] == "same caption"
                assert view.get("receipt_id") == (None if reread else original["receipt_id"])
                assert "_materialized_send_display" not in view
                assert view["raw"]["provider_content"] == view["raw"]["envelope_source"] == "same caption"
                assert not {"source_record", "legacy_input_events", "peer_wire_text"} & view["raw"].keys()
                if media == "attachment":
                    assert view["attachments"] == [VALID]
                elif not reread:
                    assert view["meta"] == FIXTURE
            plain = await ledger.store.get_send_receipt(STREAM, REQUEST)
            assert (plain["receipt_id"], plain["submission_confirmed"], plain["attempts"]) == (
                original["receipt_id"], True, 1)
            assert len(ledger.tmux.pastes) == 1
            if not reread:
                await ledger.archive(seq)
                ledger.reopen()

    asyncio.run(run())


def queued(uuid, text="same caption"):
    """Claude's own record of an input that waited while the agent was busy."""
    event, = normalize_claude_jsonl_record({
        "type": "attachment", "sessionId": "native-" + NAME, "uuid": uuid, "timestamp": iso_now(),
        "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": text}},
        host=HOST, session_name=NAME)
    return {**event, "stream_id": STREAM}


async def stored(ledger):
    return await ledger.store.submit(lambda conn: [json.loads(row[0]) for row in conn.execute(
        "SELECT event_json FROM session_event_tail WHERE stream_id=? ORDER BY event_id", (STREAM,))])


async def quote(ledger, uuid, recorded):
    """Another input repeats the operator's words. Returns the number of rows it is stored as.

    An agent's tell has a delivery record and stays whole. Without a record the repeated words are cut out."""
    text = uuid + ': they wrote "same caption" and wait.'
    if recorded:
        await ledger.comms.tell(dict(to_stream_id=STREAM, from_stream_id=PEER, _auth_context=PEER_AUTH,
                                     tell_id=uuid, message=text))
        text = ledger.tmux.pastes[-1]
        assert text.startswith(f"[from {PEER}] [tell:{uuid}]\n")
    assert await ledger.ingest(queued(uuid, text))
    return sum(event["raw"]["jsonl_record_uuid"] == uuid for event in await stored(ledger))


async def proven(ledger, receipt):
    occurrence = await ledger.store.submit(lambda conn: physical_send_user_occurrence(
        conn, STREAM, (REQUEST, receipt), "same caption"))
    return occurrence and occurrence.anchor


@pytest.mark.parametrize("archived", [False, True], ids=["live", "archived"])
@pytest.mark.parametrize("quotes", [1, 2])
@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "unrecorded"])
def test_a_later_quote_does_not_take_a_queued_messages_own_proof(ledger, recorded, quotes, archived):
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        own = await ledger.ingest(queued("own"))
        landed = await ledger.store.get_send_receipt(STREAM, REQUEST)
        assert (landed["delivery"], landed["reason"]) == ("landed", "provider_queued")
        assert await proven(ledger, receipt) == own
        for number in range(quotes):
            assert await quote(ledger, f"quote-{number}", recorded) == (1 if recorded else 3)
        if archived:
            await ledger.archive(own)
            ledger.reopen()
        assert await proven(ledger, receipt) == own

    asyncio.run(run())


UNPROVEN = {"merged": 1, "merged-first": 2, "unstamped": 0, "stamped-twice": 2, "quote-first": 1, "equal-sends": 0}


@pytest.mark.parametrize("case", UNPROVEN)
@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "unrecorded"])
def test_a_quoted_message_without_one_own_row_stays_unproven(ledger, recorded, case):
    """A row gets its stamp by equal words alone. Only a whole row before the quote is the message's own."""
    async def run():
        await _open(ledger.comms, ledger.sessions)
        receipt = await ledger.pending()
        if case == "equal-sends":
            await ledger.pending("send-second")
        if case == "quote-first":
            await quote(ledger, "quote", recorded)
        if case.startswith("merged"):
            assert await ledger.ingest(queued("merged", "same caption\nand one more thing"))
        if case == "unstamped":
            event = queued("own")
            assert await ledger.store.append_session_event(STREAM, event, identity=_identity_key(event), limit=100)
        elif case != "merged":
            assert await ledger.ingest(queued("own"))
        if case == "stamped-twice":
            assert await ledger.ingest(queued("again"))
        if case == "merged":
            assert await proven(ledger, receipt), "its part of the merged input proves it until something repeats it"
        if case != "quote-first":
            await quote(ledger, "quote", recorded)
        # The words cut out of an unrecorded quote get the stamp too, unless two sends could own them.
        stamps = UNPROVEN[case] + (not recorded and case != "equal-sends")
        assert [(event["request_id"], event["receipt_id"]) for event in await stored(ledger)
                if event.get("receipt_id")] == [(REQUEST, receipt)] * stamps
        assert await proven(ledger, receipt) is None

    asyncio.run(run())
