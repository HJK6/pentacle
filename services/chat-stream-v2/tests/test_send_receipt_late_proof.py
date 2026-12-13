"""Late receipt proof journeys use synthetic intent and provider records only."""
import asyncio
import hashlib
import json
import sqlite3

import pytest

import receipt_proof
from server import Server
from main import assemble_server
from store import SESSION_EVENT_TAIL_DDL, Store
from test_send_receipts import TARGET, _VisibleSessions


GENERATION = "synthetic-generation"
BIRTH = "2026-10-05T09:00:00Z"
CLAIM = "2026-10-05T10:00:00Z"
EVENT_TIME = "2026-10-05T10:00:10Z"
BODY = "Synthetic handoff for receipt proof."


def intent():
    proof = {"logical_id": "SYNTH-LOGICAL-ONE", "target": TARGET,
             "generation": GENERATION, "sequence": 1}
    key = "dot-email-" + hashlib.sha256(
        (proof["logical_id"] + TARGET + GENERATION + "1").encode()).hexdigest()[:40]
    return key, proof


async def setup_receipt(tmp_path):
    store = Store(str(tmp_path / "sessions.db"))
    store.start()
    host, name = TARGET.split(":", 1)
    await store.open_session(host, name, created_at=BIRTH,
                             session_generation=GENERATION, visibility="visible")
    key, proof = intent()
    await store.append_send_receipt(
        to_stream_id=TARGET, request_id=key, receipt_id="synthetic-receipt",
        state="accepted", wire_text=BODY, display_text=BODY, attachments=[],
        delivery="committed_pending_proof", submission_confirmed=False,
        reason="submit_unconfirmed", attempts=1, created_at=CLAIM)
    return store, key, proof


async def add_proof(store, key, *, archive_only=False):
    event = {"kind": "USER", "provider": "claude", "stream_id": TARGET,
             "text": BODY, "timestamp": EVENT_TIME, "request_id": key,
             "receipt_id": "synthetic-receipt"}
    identity = json.dumps([TARGET, "claude", "synthetic-record", 0, "USER"])
    await store.append_session_event(TARGET, event, identity=identity, limit=100)
    if archive_only:
        row = await store.submit(lambda c: dict(c.execute(
            "SELECT * FROM session_event_tail WHERE identity=?", (identity,)).fetchone()))
        with sqlite3.connect(str(store.path).replace("sessions.db", "sessions_archive.db")) as archive:
            archive.execute(SESSION_EVENT_TAIL_DDL)
            names = list(row)
            archive.execute("INSERT INTO session_event_tail (" + ",".join(names) +
                            ") VALUES (" + ",".join("?" for _ in names) + ")",
                            [row[n] for n in names])
        await store.submit(lambda c: (c.execute(
            "DELETE FROM session_event_tail WHERE identity=?", (identity,)), c.commit()))


class _RecordingComms:
    def __init__(self):
        self.calls = []

    async def send(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("Receipt lookup must not send")


async def read_receipt(store, key, proof, comms=None):
    server = assemble_server(store=store, sessions=_VisibleSessions(), comms=comms)
    msg = {"type": "send.receipt.get", "to_stream_id": TARGET, "request_id": key}
    if proof is not None:
        msg["original_request"] = proof
    (reply,) = await server._dispatch(json.dumps(msg))
    assert reply["type"] == "send.receipt.get.ok"
    return reply["receipts"][0]


@pytest.mark.parametrize("case", ["exact", "coalesced", "legacy_replay", "rival", "wrong_receipt",
                                  "old_generation", "replayed", "queued_unstamped", "queued_wrong_transport"])
def test_native_user_settles_only_its_original_send(tmp_path, case):
    """Exercise the native append and ordinary receipt lookup without a provider process."""
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        host, name = TARGET.split(":", 1)
        receipt = dict(to_stream_id=TARGET, request_id="send-native", receipt_id="receipt-native",
                       optimistic_id="native-one",
                       state="accepted", delivery="committed_pending_proof", attempts=1,
                       wire_text=BODY, display_text=BODY, attachments=[], submission_confirmed=False,
                       created_at=CLAIM)
        event = dict(kind="USER", stream_id=TARGET, provider="claude", text=BODY,
                     timestamp=EVENT_TIME, request_id=receipt["request_id"], receipt_id=receipt["receipt_id"])
        proof = dict(to_stream_id=TARGET, proof_session_created_at=BIRTH,
                     proof_generation=GENERATION if case != "old_generation" else "previous-generation",
                     proof_watermark=0, proof_watermark_state="reachable", wire_text=BODY,
                     wire_length=len(BODY), wire_sha256=hashlib.sha256(BODY.encode()).hexdigest())
        try:
            if case == "replayed":
                await store.open_session(host, name, created_at="2026-10-04T09:00:00Z",
                                         session_generation="previous-generation")
                assert await store.append_session_event(TARGET, event, identity="native-user", limit=100)
                # The resumed lifecycle can retain this record in history, but
                # ingest must not credit it to a new send in that lifecycle.
            await store.open_session(host, name, created_at=BIRTH, session_generation=GENERATION)
            await store.append_send_receipt(**receipt, meta_json=json.dumps({"_input_proof": proof}))
            if case in {"rival", "coalesced", "legacy_replay"}:
                other = {**receipt, "request_id": "send-other", "receipt_id": "receipt-other"}
                if case == "rival":
                    await store.append_send_receipt(**other, meta_json=json.dumps({"_input_proof": proof}))
                else:
                    source = [receipt["request_id"], receipt["receipt_id"]]
                    if case == "legacy_replay":
                        other["request_id"] = source[0]
                    await store.append_send_receipt(**other, reason=f"coalesced_replay:{source[0]}",
                                                    meta_json=json.dumps({"_replay_source": source}))
                event.update(request_id=other["request_id"], receipt_id=other["receipt_id"])
            elif case == "wrong_receipt":
                event["receipt_id"] = "unrelated-receipt"
            elif case.startswith("queued_"):
                event["raw"] = {"subtype": "queued-command", "source": "structured", "transport": "claude-jsonl"}
                if case == "queued_unstamped":
                    event.pop("request_id")
                    event.pop("receipt_id")
                else:
                    event["raw"]["transport"] = "tmux"
            event_id = await store.append_session_event(TARGET, event, identity="native-user", limit=100)
            assert (event_id is None) == (case == "replayed")
            original = await read_receipt(store, receipt["request_id"], None)
            settled = case in {"exact", "coalesced", "legacy_replay"}
            assert (original["receipt_id"], original["submission_confirmed"], original["attempts"]) == (
                receipt["receipt_id"], settled, 1,
            )
            assert original["delivery"] == ("landed" if settled else "committed_pending_proof")
            if case in {"rival", "coalesced"}:
                other_result = await read_receipt(store, other["request_id"], None)
                assert not other_result["submission_confirmed"]
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["wrong_sender", "unverified", "wrong_request", "wrong_stamp",
                                  "multiple_headers", "rival", "old_event", "prior_watermark"])
async def test_peer_queue_echo_rejects_unowned_or_historical_input(tmp_path, case):
    store = Store(str(tmp_path / "sessions.db"))
    store.start()
    sender, request, receipt = "fixture:sender", "send-native", "receipt-native"
    wire = f"[from {sender}] [send:{request}]\n{BODY}"
    if case == "multiple_headers":
        wire += f"\n[from {sender}] [send:other]\nsecond message"
    event = dict(kind="USER", provider="claude", stream_id=TARGET, text=wire,
                 timestamp=BIRTH if case == "old_event" else EVENT_TIME,
                 raw={"subtype": "queued-command", "source": "structured", "transport": "claude-jsonl"})
    if case == "wrong_stamp":
        event.update(request_id=request, receipt_id="other-receipt")
    try:
        await store.open_session(*TARGET.split(":"), created_at=BIRTH, session_generation=GENERATION)
        watermark = 0
        if case == "prior_watermark":
            watermark = await store.append_session_event(TARGET, event, identity="queued-user", limit=100)
        proof = dict(to_stream_id=TARGET, proof_session_created_at=BIRTH, proof_generation=GENERATION,
                     proof_watermark=watermark, proof_watermark_state="reachable", wire_text=wire,
                     wire_length=len(wire), wire_sha256=hashlib.sha256(wire.encode()).hexdigest(),
                     from_stream_id="fixture:other" if case == "wrong_sender" else sender,
                     sender_verified=case != "unverified", sender_kind="peer")
        if case == "wrong_request":
            request = "different-request"
        row = dict(to_stream_id=TARGET, request_id=request, receipt_id=receipt, state="accepted",
                   wire_text=wire, display_text=BODY, attachments=[], submission_confirmed=False,
                   delivery="committed_pending_proof", attempts=1, created_at=CLAIM,
                   meta_json=json.dumps({"_input_proof": proof}))
        await store.append_send_receipt(**row)
        if case == "rival":
            await store.append_send_receipt(**{**row, "request_id": "rival", "receipt_id": "rival-receipt"})
        await store.append_session_event(TARGET, event, identity="queued-user", limit=100)
        pending = await store.get_send_receipt(TARGET, request)
        assert (pending["state"], pending["delivery"], pending["attempts"]) == (
            "accepted", "committed_pending_proof", 1)
    finally:
        store.stop()


def test_transcript_replay_settles_legacy_bound_pending_receipt(tmp_path):
    """Reopen the three receipt rows written by the prior native-input binder."""
    async def run():
        path = str(tmp_path / "sessions.db")
        event = dict(kind="USER", stream_id=TARGET, provider="claude", text=BODY,
                     timestamp=EVENT_TIME, request_id="send-legacy", receipt_id="receipt-legacy")
        proof = dict(to_stream_id=TARGET, proof_session_created_at=BIRTH, proof_generation=GENERATION,
                     proof_watermark=0, proof_watermark_state="reachable", wire_text=BODY,
                     wire_length=len(BODY), wire_sha256=hashlib.sha256(BODY.encode()).hexdigest())
        row = dict(to_stream_id=TARGET, request_id=event["request_id"], receipt_id=event["receipt_id"],
                   state="accepted", wire_text=BODY, display_text=BODY, attachments=[], submission_confirmed=False)
        store = Store(path)
        store.start()
        try:
            await store.open_session(*TARGET.split(":"), created_at=BIRTH, session_generation=GENERATION)
            event_id = await store.append_session_event(TARGET, event, identity="legacy-user", limit=100)
            assert event_id is not None
            await store.append_send_receipt(**row, delivery="accepted", attempts=0, created_at=CLAIM,
                                            meta_json=json.dumps({"_input_proof": proof}))
            await store.append_send_receipt(**row, delivery="committed_pending_proof", attempts=1,
                                            created_at=CLAIM, meta_json=json.dumps({"_input_proof": proof}))
            bound = {**proof, "proof_state": "proven", "proof_event_id": event_id}
            await store.append_send_receipt(**row, delivery="accepted", attempts=0,
                                            created_at="2026-10-05T10:00:15Z",
                                            meta_json=json.dumps({"_input_proof": bound}))
        finally:
            store.stop()

        store = Store(path)
        store.start()
        try:
            for _ in range(2):
                assert await store.append_session_event(TARGET, event, identity="legacy-user", limit=100) is None
                receipt = await read_receipt(store, row["request_id"], None)
                assert (receipt["receipt_id"], receipt["delivery"], receipt["attempts"]) == (
                    row["receipt_id"], "landed", 1,
                )
            landed_count = await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_send_receipts WHERE request_id=? AND state='landed'",
                (row["request_id"],)).fetchone()[0])
            assert landed_count == 1
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("archive_only", [False, True])
def test_late_provider_proof_promotes_without_resending(tmp_path, archive_only):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key, archive_only=archive_only)
            comms = _RecordingComms()
            row = await read_receipt(store, key, proof, comms=comms)
            assert comms.calls == []
            assert row["state"] == "landed"
            assert row["submission_confirmed"] is True
            history = await store.submit(lambda c: c.execute(
                "SELECT state FROM v2_send_receipts WHERE request_id=? ORDER BY rowid",
                (key,)).fetchall())
            assert [r[0] for r in history] == ["accepted", "landed"]
            await read_receipt(store, key, proof, comms=comms)
            assert comms.calls == []
            count = await store.submit(lambda c: c.execute(
                "SELECT COUNT(*) FROM v2_send_receipts WHERE request_id=?", (key,)).fetchone()[0])
            assert count == 2
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("event_generation", [GENERATION, "earlier-generation"])
def test_original_request_lookup_requires_matching_explicit_user_generation(tmp_path, event_generation):
    from ingest import append_ingested_event

    async def run():
        store, key, proof = await setup_receipt(tmp_path)

        async def discard(_frame):
            pass

        try:
            event = dict(kind="USER", provider="claude", stream_id=TARGET, text=BODY,
                         timestamp=EVENT_TIME, request_id=key, receipt_id="synthetic-receipt",
                         session_generation=event_generation,
                         raw={"jsonl_record_uuid": "legacy-user", "jsonl_event_index": 0})
            await append_ingested_event(store, discard, event, recent_limit=100)
            assert not (await read_receipt(store, key, None))["submission_confirmed"]
            read = await read_receipt(store, key, proof)
            assert read["submission_confirmed"] is (event_generation == GENERATION)
            assert (await read_receipt(store, key, None)) == read
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("over_limit", [False, True])
def test_hot_proof_payload_read_keeps_lifecycle_bound(tmp_path, monkeypatch, over_limit):
    monkeypatch.setattr(receipt_proof, "HOT_ROW_LIMIT", 3)

    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        claim = receipt_proof.epoch(CLAIM)
        payload_timestamps = []

        def seed_and_count(conn):
            conn.execute("UPDATE session_event_tail SET recorded_at=?", (claim,))
            conn.executemany(
                "INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,recorded_at) "
                "VALUES(?,?,?,?,?)",
                [(TARGET, BIRTH, f"before-claim-{i}", "malformed json", claim - 1)
                 for i in range(2 + over_limit)],
            )
            conn.commit()
            original = conn.row_factory

            def counting_factory(cursor, row):
                names = [column[0] for column in cursor.description]
                if "event_json" in names and "recorded_at" in names:
                    payload_timestamps.append(row[names.index("recorded_at")])
                return original(cursor, row)

            conn.row_factory = counting_factory
            return original

        try:
            await add_proof(store, key)
            original = await store.submit(seed_and_count)
            try:
                row = await read_receipt(store, key, proof)
            finally:
                await store.submit(lambda conn: setattr(conn, "row_factory", original))
            assert row["state"] == ("accepted" if over_limit else "landed")
            assert payload_timestamps == ([] if over_limit else [claim])
        finally:
            store.stop()

    asyncio.run(run())


def test_missing_original_request_keeps_ordinary_read(tmp_path):
    async def run():
        store, key, _ = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            assert (await read_receipt(store, key, None))["state"] == "accepted"
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("damage", ["logical_id", "target", "generation", "sequence", "extra", "bool"])
def test_invalid_preimage_never_promotes(tmp_path, damage):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            if damage == "extra":
                proof["extra"] = "untrusted"
            elif damage == "bool":
                proof["sequence"] = True
            else:
                proof[damage] = "wrong" if damage != "sequence" else 2
            assert (await read_receipt(store, key, proof))["state"] == "accepted"
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("race", ["generation", "second_identity", "insert_delete", "receipt_body", "not_landed"])
def test_change_during_archive_lookup_refuses(tmp_path, monkeypatch, race):
    import receipt_proof
    real = receipt_proof.scan_archive

    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            def racing(path, target, birth, claim):
                with sqlite3.connect(store.path) as c:
                    if race == "generation":
                        c.execute("UPDATE v2_session_generations SET generation='changed'")
                    elif race in {"second_identity", "insert_delete"}:
                        row = c.execute("SELECT stream_id,session_created_at,event_json,event_ts,recorded_at FROM session_event_tail LIMIT 1").fetchone()
                        c.execute("INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,event_ts,recorded_at,identity) VALUES (?,?,?, ?,?,?,?)",
                                  (row[0], row[1], "other-key", row[2], row[3], row[4], "other-identity"))
                        if race == "insert_delete":
                            c.execute("DELETE FROM session_event_tail WHERE identity='other-identity'")
                    elif race == "receipt_body":
                        # Fixture-only simulation of a new contradictory immutable row.
                        c.execute("INSERT INTO v2_send_receipts SELECT to_stream_id,request_id,receipt_id,state,optimistic_id,wire_digest,'changed body',content_kind,attachments_json,delivery,submission_confirmed,reason,attempts,created_at,from_stream_id,actor_stream_id,actor_trusted,meta_json FROM v2_send_receipts LIMIT 1")
                    else:
                        c.execute("INSERT INTO v2_send_receipts SELECT to_stream_id,request_id,receipt_id,'not_landed',optimistic_id,wire_digest,display_text,content_kind,attachments_json,'not_landed',0,reason,attempts,created_at,from_stream_id,actor_stream_id,actor_trusted,meta_json FROM v2_send_receipts LIMIT 1")
                return real(path, target, birth, claim)
            monkeypatch.setattr(receipt_proof, "scan_archive", racing)
            assert (await read_receipt(store, key, proof))["state"] != "landed"
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("later", ["pending", "body", "provenance", "terminal", "terminal_pending"])
def test_precedence_only_for_identical_pending_history(tmp_path, later):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            assert (await read_receipt(store, key, proof))["state"] == "landed"
            async def append(state, body=BODY, actor=None):
                await store.append_send_receipt(
                    to_stream_id=TARGET, request_id=key, receipt_id="synthetic-receipt",
                    state=state, wire_text=body, display_text=body, attachments=[],
                    delivery="committed_pending_proof" if state == "accepted" else state,
                    submission_confirmed=False, reason="submit_unconfirmed", attempts=1,
                    actor_stream_id=actor)
            if later in {"terminal", "terminal_pending"}:
                await append("not_landed")
            if later != "terminal":
                await append("accepted", "changed" if later == "body" else BODY,
                             "fixture:other" if later == "provenance" else None)
            row = await read_receipt(store, key, proof)
            assert (row["state"] == "landed") == (later == "pending")
            ordinary = await store.get_send_receipt(TARGET, key)
            assert (ordinary["state"] == "landed") == (later == "pending")
        finally:
            store.stop()
    asyncio.run(run())


def test_private_preimage_is_not_returned_or_logged(tmp_path, caplog, monkeypatch):
    import receipt_proof
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            monkeypatch.setattr(receipt_proof, "scan_archive", lambda *_: (_ for _ in ()).throw(RuntimeError(proof["logical_id"])))
            row = await read_receipt(store, key, proof)
            assert row["state"] == "accepted"
            assert proof["logical_id"] not in json.dumps(row)
            assert proof["logical_id"] not in caplog.text
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("damage", ["old_time", "wrong_stamp", "wrong_body", "wrong_lifecycle", "two_identities", "nonmonotone"])
def test_unproven_or_ambiguous_provider_event_refuses(tmp_path, damage):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            def alter(c):
                row = dict(c.execute("SELECT * FROM session_event_tail LIMIT 1").fetchone())
                event = json.loads(row["event_json"])
                if damage == "old_time":
                    event["timestamp"] = "2026-10-05T09:59:59Z"
                elif damage == "wrong_stamp":
                    event["request_id"] = "other-request"
                elif damage == "wrong_body":
                    event["text"] = "Different synthetic body"
                elif damage == "wrong_lifecycle":
                    c.execute("UPDATE session_event_tail SET session_created_at='other-lifecycle'")
                else:
                    if damage == "nonmonotone":
                        c.execute("INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,recorded_at,identity) VALUES (?,?,?,?,?,?)",
                                  (TARGET, BIRTH, "old-between", json.dumps({"kind": "USER", "text": "irrelevant"}), 0, "old-between"))
                    event["timestamp"] = "2026-10-05T10:00:11Z"
                    c.execute("INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,event_ts,recorded_at,identity) VALUES (?,?,?,?,?,?,?)",
                              (TARGET, BIRTH, "second-record", json.dumps(event), event["timestamp"], row["recorded_at"], "second-record"))
                if damage in {"old_time", "wrong_stamp", "wrong_body"}:
                    c.execute("UPDATE session_event_tail SET event_json=?", (json.dumps(event),))
                c.commit()
            await store.submit(alter)
            assert (await read_receipt(store, key, proof))["state"] == "accepted"
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("conflicting", [False, True])
def test_same_identity_hot_archive_copies(conflicting, tmp_path):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            row = await store.submit(lambda c: dict(c.execute("SELECT * FROM session_event_tail").fetchone()))
            row["event_id"] += 100
            if conflicting:
                event = json.loads(row["event_json"]); event["text"] = "Conflicting copy"
                row["event_json"] = json.dumps(event)
            with sqlite3.connect(tmp_path / "sessions_archive.db") as c:
                c.execute(SESSION_EVENT_TAIL_DDL)
                c.execute("INSERT INTO session_event_tail (" + ",".join(row) + ") VALUES (" + ",".join("?" for _ in row) + ")", tuple(row.values()))
            assert ((await read_receipt(store, key, proof))["state"] == "landed") is not conflicting
        finally:
            store.stop()
    asyncio.run(run())


def test_concurrent_reconciliation_appends_one_outcome(tmp_path):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            rows = await asyncio.gather(*(read_receipt(store, key, proof) for _ in range(10)))
            assert all(r["state"] == "landed" for r in rows)
            count = await store.submit(lambda c: c.execute("SELECT COUNT(*) FROM v2_send_receipts").fetchone()[0])
            assert count == 2
        finally:
            store.stop()
    asyncio.run(run())


def test_missing_proof_does_not_scan_event_archive(tmp_path, monkeypatch):
    import receipt_proof
    calls = []
    monkeypatch.setattr(receipt_proof, "scan_archive", lambda *_: calls.append(1))
    async def run():
        store, key, _ = await setup_receipt(tmp_path)
        try:
            # Receipt identity now bootstraps a paired archive. An ordinary
            # read must still neither scan event proof nor alter that archive.
            archive = tmp_path / "sessions_archive.db"
            before = archive.read_bytes()
            assert (await read_receipt(store, key, None))["state"] == "accepted"
            assert not calls and archive.read_bytes() == before
        finally:
            store.stop()
    asyncio.run(run())

@pytest.mark.parametrize('damage', ['terminal', 'body', 'actor', 'receipt_id'])
def test_contradictory_history_cannot_gain_fresh_landing(tmp_path, damage):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await store.append_send_receipt(
                to_stream_id=TARGET, request_id=key,
                receipt_id='different-receipt' if damage == 'receipt_id' else 'synthetic-receipt',
                state='not_landed' if damage == 'terminal' else 'accepted',
                wire_text='changed' if damage == 'body' else BODY,
                display_text='changed' if damage == 'body' else BODY,
                attachments=[], delivery='committed_pending_proof',
                submission_confirmed=False,
                actor_stream_id='fixture:other' if damage == 'actor' else None)
            await store.append_send_receipt(
                to_stream_id=TARGET, request_id=key, receipt_id='synthetic-receipt',
                state='accepted', wire_text=BODY, display_text=BODY, attachments=[],
                delivery='committed_pending_proof', submission_confirmed=False)
            await add_proof(store, key)
            assert (await read_receipt(store, key, proof))['state'] == 'accepted'
        finally:
            store.stop()
    asyncio.run(run())

@pytest.mark.parametrize('bound', ['hot', 'archive', 'deadline'])
def test_incomplete_lookup_remains_pending(tmp_path, monkeypatch, bound):
    import receipt_proof
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key, archive_only=bound != 'hot')
            if bound == 'hot':
                monkeypatch.setattr(receipt_proof, 'HOT_ROW_LIMIT', 0)
            elif bound == 'archive':
                monkeypatch.setattr(receipt_proof, 'ARCHIVE_USER_LIMIT', 0)
            else:
                monkeypatch.setattr(receipt_proof, 'ARCHIVE_SECONDS', 0)
            assert (await read_receipt(store, key, proof))['state'] == 'accepted'
        finally:
            store.stop()
    asyncio.run(run())


def test_event_before_final_pending_receipt_retains_original_claim(tmp_path):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            await store.append_send_receipt(
                to_stream_id=TARGET, request_id=key, receipt_id='synthetic-receipt',
                state='accepted', wire_text=BODY, display_text=BODY, attachments=[],
                delivery='committed_pending_proof', submission_confirmed=False,
                created_at='2026-10-05T10:00:20Z')
            assert (await read_receipt(store, key, proof))['state'] == 'landed'
        finally:
            store.stop()
    asyncio.run(run())


def test_read_only_archive_and_private_preimage_never_stored(tmp_path):
    import hashlib
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key, archive_only=True)
            archive = tmp_path / 'sessions_archive.db'
            before = hashlib.sha256(archive.read_bytes()).hexdigest()
            assert (await read_receipt(store, key, proof))['state'] == 'landed'
            assert hashlib.sha256(archive.read_bytes()).hexdigest() == before
            for p in tmp_path.glob('sessions*'):
                if p.is_file():
                    assert proof['logical_id'].encode() not in p.read_bytes()
        finally:
            store.stop()
    asyncio.run(run())


def test_plain_read_and_valid_proof_preserve_access_guard(tmp_path, monkeypatch):
    from sessions import VerbError
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            server = assemble_server(store=store, sessions=_VisibleSessions())
            calls = []
            async def forbidden(*args, **kwargs):
                calls.append(True)
                raise AssertionError('proof lookup preceded access guard')
            monkeypatch.setattr(store, 'reconcile_send_receipt', forbidden)
            for value in (None, proof):
                message = {'type': 'send.receipt.get', 'to_stream_id': TARGET,
                           'request_id': key, 'original_request': value,
                           '_auth_context': {'scoped_principal': True,
                                             'scope_stream': 'fixture:other'}}
                with pytest.raises(VerbError):
                    await server._on_send_receipt_get(message)
            assert not calls
        finally:
            store.stop()
    asyncio.run(run())


def test_qa_precedence_checks_lifecycle_birth(tmp_path):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            await add_proof(store, key)
            assert (await read_receipt(store, key, proof))["state"] == "landed"
            await store.append_send_receipt(to_stream_id=TARGET, request_id=key,
                receipt_id="synthetic-receipt", state="accepted", wire_text=BODY,
                display_text=BODY, attachments=[], delivery="committed_pending_proof",
                submission_confirmed=False, reason="submit_unconfirmed", attempts=1)
            def change_birth(c):
                c.execute("UPDATE sessions SET created_at='2026-10-05T11:00:00Z'")
                c.commit()
            await store.submit(change_birth)
            assert (await store.get_send_receipt(TARGET, key))["state"] == "accepted"
            assert (await read_receipt(store, key, proof))["state"] == "accepted"
        finally:
            store.stop()
    asyncio.run(run())


def _copy_to_archive(tmp_path, row):
    with sqlite3.connect(tmp_path / "sessions_archive.db") as c:
        c.execute(SESSION_EVENT_TAIL_DDL)
        c.execute("INSERT INTO session_event_tail (" + ",".join(row) + ") VALUES (" +
                  ",".join("?" for _ in row) + ")", tuple(row.values()))


@pytest.mark.parametrize("copies", [1, 2])
def test_empty_identity_event_in_both_stores_is_one_match(copies, tmp_path):
    """Retention copies before it deletes: one physical event may be in both files."""
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            event = {"kind": "USER", "provider": "claude", "stream_id": TARGET, "text": BODY,
                     "timestamp": EVENT_TIME, "request_id": key, "receipt_id": "synthetic-receipt"}
            await store.append_session_event(TARGET, event, identity=None, limit=100)
            row = await store.submit(lambda c: dict(c.execute("SELECT * FROM session_event_tail").fetchone()))
            assert row["identity"] is None
            if copies == 2:
                _copy_to_archive(tmp_path, row)
            assert (await read_receipt(store, key, proof))["state"] == "landed"
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("difference", ["event_id", "payload"])
def test_empty_identity_different_events_stay_ambiguous(difference, tmp_path):
    async def run():
        store, key, proof = await setup_receipt(tmp_path)
        try:
            event = {"kind": "USER", "provider": "claude", "stream_id": TARGET, "text": BODY,
                     "timestamp": EVENT_TIME, "request_id": key, "receipt_id": "synthetic-receipt"}
            await store.append_session_event(TARGET, event, identity=None, limit=100)
            row = await store.submit(lambda c: dict(c.execute("SELECT * FROM session_event_tail").fetchone()))
            other = dict(row)
            if difference == "event_id":
                other["event_id"] += 100
                other["event_key"] += "-other"
            else:
                other["event_json"] = json.dumps({**event, "attachment_count": 0})
            _copy_to_archive(tmp_path, other)
            receipt = await read_receipt(store, key, proof)
            assert receipt["state"] == "accepted"
            rows = [{**row, "proof_store": "hot"}, {**other, "proof_store": "archive"}]
            stored = await store.submit(lambda c: dict(c.execute(
                "SELECT * FROM v2_send_receipts WHERE request_id=?", (key,)).fetchone()))
            claim = receipt_proof.epoch(CLAIM)
            digest = lambda text: hashlib.sha256(text.encode()).hexdigest()
            assert receipt_proof.decide(rows, stored, BIRTH, claim, digest, generation=GENERATION) == (
                False, "ambiguous_identities")
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("archive_only", [False, True])
def test_proof_after_deadline_settlement_is_recorded_once_as_late_proof(tmp_path, archive_only):
    async def run():
        import time as clock
        store, key, proof = await setup_receipt(tmp_path)
        try:
            settled = await store.reconcile_send_receipt(TARGET, key, settle_unproved_before=clock.time())
            assert settled is not None and settled["delivery"] == "unproved_after_deadline"
            await add_proof(store, key, archive_only=archive_only)
            comms = _RecordingComms()
            for _ in range(2):
                row = await read_receipt(store, key, proof, comms=comms)
                assert (row["state"], row["delivery"], row["submission_confirmed"]) == (
                    "accepted", "unproved_after_deadline", False)
                assert row["confirmation_status"] == "unproved_after_deadline" and row["do_not_resubmit"] is True
                assert row["late_proof"] is True
            assert comms.calls == []
            history = await store.submit(lambda c: c.execute(
                "SELECT state, delivery, reason FROM v2_send_receipts WHERE request_id=? ORDER BY rowid",
                (key,)).fetchall())
            assert [tuple(r) for r in history] == [
                ("accepted", "committed_pending_proof", "submit_unconfirmed"),
                ("accepted", "unproved_after_deadline", "submit_unconfirmed"),
                ("accepted", "unproved_after_deadline", "late_proof:late_user_proof"),
            ]
        finally:
            store.stop()
    asyncio.run(run())


def test_native_user_after_deadline_settlement_records_late_proof_once(tmp_path):
    async def run():
        import time as clock
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        host, name = TARGET.split(":", 1)
        receipt = dict(to_stream_id=TARGET, request_id="send-native", receipt_id="receipt-native",
                       optimistic_id="native-one", state="accepted", delivery="committed_pending_proof",
                       attempts=1, wire_text=BODY, display_text=BODY, attachments=[],
                       submission_confirmed=False, created_at=CLAIM)
        event = dict(kind="USER", stream_id=TARGET, provider="claude", text=BODY, timestamp=EVENT_TIME,
                     request_id=receipt["request_id"], receipt_id=receipt["receipt_id"])
        proof = dict(to_stream_id=TARGET, proof_session_created_at=BIRTH, proof_generation=GENERATION,
                     proof_watermark=0, proof_watermark_state="reachable", wire_text=BODY,
                     wire_length=len(BODY), wire_sha256=hashlib.sha256(BODY.encode()).hexdigest())
        try:
            await store.open_session(host, name, created_at=BIRTH, session_generation=GENERATION)
            await store.append_send_receipt(**receipt, meta_json=json.dumps({"_input_proof": proof}))
            await store.reconcile_send_receipt(TARGET, "send-native", settle_unproved_before=clock.time())
            await store.append_session_event(TARGET, event, identity="native-user", limit=100)
            for _ in range(2):
                row = await read_receipt(store, "send-native", None)
                assert (row["state"], row["delivery"], row.get("late_proof")) == (
                    "accepted", "unproved_after_deadline", True)
            reasons = await store.submit(lambda c: [r[0] for r in c.execute(
                "SELECT reason FROM v2_send_receipts WHERE request_id='send-native' ORDER BY rowid")])
            assert reasons[-1] == "late_proof:native_user_proof"
            assert reasons.count("late_proof:native_user_proof") == 1
        finally:
            store.stop()
    asyncio.run(run())
