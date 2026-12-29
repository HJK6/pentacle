"""A queued send's proof reads what can decide it, and answers exactly like a full read."""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

import tell_proof
from claude_jsonl_norm import normalize_claude_jsonl_record
from loop_watchdog import RequestTiming, request_timing
from retention import (DELIVERY_PROOF_TARGET, DELIVERY_PROOF_VALID, DELIVERY_PROOF_WIRE,
                       initialize_history_pair)
from submission_events import provider_text_digest
from test_store_reader import db, rendezvous  # noqa: F401

TARGET, OTHER, BIRTH, WIRE = "host-a:seat", "host-a:other", "2026-09-01T00:00:00Z", "the exact wire"


def test_queued_proof_does_not_read_unrelated_events_or_deliveries(tmp_path, monkeypatch):
    import thread_filing
    import thread_tags as tags
    from test_send_transcript_proof import HOST, NAME, STREAM, QueueMap, SilentTmux, _new_comms, bare_ingest

    async def body():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.ingest, comms.queue_map = bare_ingest(sessions), QueueMap()
        tmux.on_paste = lambda text: comms.queue_map.add(STREAM, text)

        def resolve(conn):
            return thread_filing._proven_input(conn, tags.receipt_rows(conn, "queued", STREAM), STREAM,
                                               tags.archived_event_table(conn))

        async def decoded():
            calls = []
            counting = SimpleNamespace(**{**vars(json), "loads": lambda *a, **k: calls.append(1) or json.loads(*a, **k)})
            with monkeypatch.context() as patch:
                patch.setattr(tell_proof, "json", counting)
                source = await store.read_history(resolve)
            assert source is not None and source["identity"] == "input"
            return len(calls)

        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(dict(
                stream_id=STREAM, message="Open the discussion", request_id="queued",
                _auth_context=dict(operator_authenticated=True, operator_principal="operator:fixture")))
            assert result.get("provider_queued"), result
            event, = normalize_claude_jsonl_record({
                "type": "attachment", "timestamp": tags.timestamp(), "uuid": "input", "sessionId": "native-" + NAME,
                "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": tmux.pastes[0]}},
                host=HOST, session_name=NAME)
            event = await store.stamp_event_with_send_receipt(dict(event, stream_id=STREAM))
            await store.append_session_event(STREAM, event, identity="input", limit=1000)
            alone = await decoded()

            def noise(conn):
                birth = conn.execute("SELECT session_created_at FROM session_event_tail WHERE identity='input'").fetchone()[0]
                with conn:
                    for number in range(300):
                        conn.execute("INSERT INTO v2_tell_deliveries VALUES (?,?,1)", (
                            f"tell-{number}", json.dumps({"delivery": {"to_stream_id": OTHER, "text": "elsewhere"}})))
                        conn.execute("""INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,
                            recorded_at,identity) VALUES (?,?,?,?,?,?)""", (
                            STREAM, birth, f"key-{number}", json.dumps({"kind": "TOOL", "text": "work"}), 1, f"n-{number}"))
            await store.submit(noise)
            # Two readings of the interval decide a queued send. Neither may grow with other traffic.
            assert await decoded() == alone < 20

            def malformed(conn):
                with conn:
                    conn.execute("UPDATE session_event_tail SET event_json=? WHERE identity='n-7'", (json.dumps({"kind": []}),))
            await store.submit(malformed)
            # An unrelated damaged row cannot undo an already bound input.
            assert (await store.read_history(resolve))["identity"] == "input"
        finally:
            store.stop()

    asyncio.run(body())


def _full_rival(rows, delivery, event_id, digest):
    """The rule over every stored delivery, as it was read before."""
    for tell_id, reply in rows:
        if tell_id == delivery["tell_id"]:
            continue
        try:
            other = json.loads(reply).get("delivery") or {}
            lower, upper = other.get("proof_watermark"), other.get("proof_event_id")
            if (other.get("to_stream_id") == delivery["to_stream_id"]
                    and other.get("proof_generation") == delivery["proof_generation"]
                    and type(lower) is int and lower < event_id
                    and not (type(upper) is int and upper <= delivery["proof_watermark"])
                    and provider_text_digest(other.get("text")) == digest):
                return True
        except (TypeError, ValueError, AttributeError):
            return True
    return False


def _delivery(**changes):
    return json.dumps({"delivery": {"to_stream_id": TARGET, "text": WIRE, "proof_generation": "gen",
                                    "proof_watermark": 3, **changes}})


@pytest.mark.parametrize("reply", [
    _delivery(), _delivery(proof_watermark=9), _delivery(proof_event_id=4), _delivery(proof_event_id=6),
    _delivery(proof_generation="old"), _delivery(text="another"), _delivery(text=None), _delivery(text=["list"]),
    _delivery(to_stream_id=OTHER), _delivery(to_stream_id=None), _delivery(to_stream_id=7),
    _delivery(proof_watermark=None), '{"delivery": null}', '{"delivery": []}', '{"delivery": ["x"]}',
    '{"delivery": "text"}', "{}", "[]", "null", '"text"', "not json", '{"delivery": {', "",
    '{"delivery": {"proof_watermark": NaN}}',
])
def test_rival_deliveries_match_a_full_read(reply):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE v2_tell_deliveries(tell_id TEXT PRIMARY KEY,reply TEXT NOT NULL,created_at REAL NOT NULL)")
    conn.execute(f"CREATE INDEX idx_delivery_proof_wire ON v2_tell_deliveries({DELIVERY_PROOF_TARGET},"
                 f"{DELIVERY_PROOF_WIRE}) WHERE {DELIVERY_PROOF_VALID}")
    rows = [("mine", _delivery()), ("far", _delivery(to_stream_id=OTHER)), ("odd", reply)]
    conn.executemany("INSERT INTO v2_tell_deliveries VALUES (?,?,1)", rows)
    delivery = dict(tell_id="mine", to_stream_id=TARGET, text=WIRE, proof_generation="gen", proof_watermark=5)
    args = delivery, 10, provider_text_digest(WIRE)
    assert tell_proof._has_rival_tell(conn, *args, deliveries=None) is _full_rival(rows, *args)
    plan = " ".join(row[3] for row in conn.execute(
        f"EXPLAIN QUERY PLAN SELECT reply FROM v2_tell_deliveries WHERE {DELIVERY_PROOF_VALID} "
        f"AND {DELIVERY_PROOF_TARGET}=?", (TARGET,)))
    assert "SEARCH" in plan and "idx_delivery_proof_wire" in plan


def _full_identities(conn, limit):
    """Every event after the watermark, decoded one by one, as it was read before."""
    digests, found = {provider_text_digest(WIRE)}, set()
    tail = conn.execute("SELECT event_json,identity FROM session_event_tail WHERE stream_id=? AND "
                        "session_created_at=? AND event_id>1 ORDER BY event_id LIMIT ?", (TARGET, BIRTH, limit + 1)).fetchall()
    if len(tail) > limit:
        return None
    for row in tail:
        event = json.loads(row["event_json"])
        if event.get("kind") not in {"USER", "TELL"}:
            continue
        candidate = tell_proof.delivery_wire(event)
        if tell_proof._send_user_candidate(event, WIRE, digests):
            if event.get("kind") != "USER" or not row["identity"]:
                return None
            found.add(row["identity"])
        elif isinstance(candidate, str) and WIRE in candidate:
            return None
    return found


def _answer(read):
    try:
        return read()
    except (TypeError, ValueError, AttributeError, sqlite3.Error):
        return None  # `send_user_occurrence` refuses on every one of these.


@pytest.mark.parametrize("limit", [4, 5, 60])
@pytest.mark.parametrize("odd", [
    {"kind": "USER", "text": WIRE}, {"kind": "TELL", "text": WIRE}, {"kind": "ASSIST_TEXT", "text": WIRE},
    {"kind": "USER", "text": "before " + WIRE}, {"kind": "USER", "raw": {"peer_wire_text": WIRE}},
    {"kind": "USER", "text": "shown", "provider_text_digest": provider_text_digest(WIRE)},
    {"kind": None, "text": WIRE}, {"text": WIRE}, {"kind": "user", "text": WIRE},
    {"kind": [], "text": "noise"}, {"kind": ["USER"], "text": WIRE}, {"kind": {}, "text": "noise"},
    {"kind": {"USER": 1}, "text": WIRE}, {"kind": 7, "text": WIRE}, {"kind": True, "text": WIRE},
    "[]", "null", "7", "not json", '{"kind": "USER", ', "",
])
def test_input_identities_match_a_full_read(monkeypatch, odd, limit):
    monkeypatch.setattr(tell_proof, "operator_dispatch", lambda *a: None)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE session_event_tail(event_id INTEGER PRIMARY KEY,stream_id TEXT,session_created_at TEXT,"
                 "event_json TEXT NOT NULL,identity TEXT)")
    plain = json.dumps({"kind": "TOOL", "text": "work"})
    events = [json.dumps({"kind": "USER", "text": WIRE}), plain, odd if isinstance(odd, str) else json.dumps(odd),
              json.dumps({"kind": "USER", "text": "other"}), json.dumps({"kind": "USER", "text": WIRE}), plain]
    conn.executemany("INSERT INTO session_event_tail(stream_id,session_created_at,event_json,identity) VALUES (?,?,?,?)",
                     [(TARGET, BIRTH, text, f"id-{number}") for number, text in enumerate(events)])
    found = _answer(lambda: tell_proof._unanchored_identities(
        conn, [("session_event_tail", limit)], TARGET, BIRTH, 1, WIRE, {provider_text_digest(WIRE)}, "gen"))
    assert found == _answer(lambda: _full_identities(conn, limit))


@pytest.mark.asyncio
async def test_slow_feature_read_never_waits_for_or_blocks_the_history_reader(db):  # noqa: F811
    def pair(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            initialize_history_pair(conn)

    await db.submit(pair)
    entered, release, hold = rendezvous()
    opening = asyncio.create_task(db.read_history(lambda conn: hold()))
    timing = RequestTiming()
    token = request_timing.set(timing)
    try:
        await asyncio.wait_for(entered.wait(), 10)
        # With an opening chat on the history reader, the slow read still finishes, archive included.
        archived = await asyncio.wait_for(db.read_feature(
            lambda conn: (conn.history_reader, str(conn.history_archive_path)), slow=True), 4)
        assert archived[0] and archived[1].endswith("sessions_archive.db")
        await asyncio.sleep(0)
        assert timing.calls == 1  # the request that waited for the slow read is charged once
    finally:
        request_timing.reset(token)
        release.set()
        await opening
    entered, release, hold = rendezvous()
    slow = asyncio.create_task(db.read_feature(lambda conn: hold(), slow=True))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        started = time.monotonic()
        assert await asyncio.wait_for(db.read_history(lambda conn: conn.execute("SELECT 1").fetchone()[0]), 4) == 1
        assert time.monotonic() - started < 4
    finally:
        release.set()
        await slow
