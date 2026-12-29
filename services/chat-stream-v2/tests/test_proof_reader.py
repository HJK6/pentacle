"""Proof polls read off the writer; only the writer decides."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import sqlite3
import threading
import time

import pytest

import comms as comms_module
from comms import Comms, _TranscriptProof
from store import Store
import submission_events
from submission_events import DurableUserEventProof, EventWatermark
from test_history_delivery_revision import STREAM, db, seed  # noqa: F401 - db is a fixture
from test_read_projection_deliveries import BIRTH

pytestmark = pytest.mark.asyncio
BODY = "a prompt of its own"
RESERVE = 0.5
RESERVED = "# AGENTS.md instructions for a fixture"


def insert(conn, text=BODY, kind="USER", key=None):
    with conn:
        return conn.execute(
            "INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,event_ts,recorded_at)"
            " VALUES(?,?,?,?,?,1)",
            (STREAM, BIRTH, key or text, json.dumps({"kind": kind, "stream_id": STREAM, "text": text}), BIRTH)).lastrowid


async def read(store, stream, **args):
    """The reader's rows. For a moment after its last answer it still counts as busy and has none."""
    async with asyncio.timeout(10):
        while (rows := await store.read_session_event_tail_for_proof(stream, wait_s=10, **args)) is None:
            await asyncio.sleep(0.001)
    return rows


@contextlib.asynccontextmanager
async def held(call):
    """Keep one store thread inside a callback until the block ends."""
    entered, release = threading.Event(), threading.Event()

    def hold(conn):
        entered.set()
        assert release.wait(20)
    task = asyncio.create_task(call(hold))
    assert await asyncio.to_thread(entered.wait, 10)
    try:
        yield release
    finally:
        release.set()
        await task


def asked(monkeypatch, store):
    """Every proof question as (reader or writer, time), with the real answers."""
    questions = []
    for name, who in (("read_session_event_tail_for_proof", "reader"),
                      ("fetch_session_event_tail_for_proof", "writer")):
        def record(original=getattr(store, name), who=who):
            async def question(*args, **kwargs):
                questions.append((who, time.monotonic()))
                return await original(*args, **kwargs)
            return question
        monkeypatch.setattr(store, name, record())
    return questions


class Pane:
    async def capture(self, name):
        return ""


async def ask(store, path, watermark, limit, *, stream=STREAM, body=BODY):
    """Each wait for proof that polls, as (proven, its limit)."""
    proof, comms = DurableUserEventProof(store, local_host="host-a"), Comms(store, None, None)
    started = time.monotonic()
    if path == "wait":
        found = (await proof.wait(stream, expected_text=body, timeout_s=limit,
                                  watermark=EventWatermark(stream, watermark, "reachable"))).proven
    elif path == "initial":
        found = (await proof.wait_for_initial_user_event(stream, expected_text=body, timeout_s=limit)).proven
    elif path == "transcript":
        found = await comms._transcript_evidence(stream, body, watermark, _TranscriptProof(deadline=started + limit))
    else:
        comms_module.SUBMISSION_EVIDENCE_TIMEOUT_S, saved = limit, comms_module.SUBMISSION_EVIDENCE_TIMEOUT_S
        try:
            found = await comms._submission_evidence(Pane(), "proof", body, "claude", baseline="",
                                                     stream_id=stream, watermark=watermark)
        finally:
            comms_module.SUBMISSION_EVIDENCE_TIMEOUT_S = saved
    return found, started + limit


PATHS = ("wait", "initial", "transcript", "pane")


async def ready(store, path):
    """A paired store and the watermark before the prompt; `initial` needs no earlier prompt."""
    await seed(store)
    if path == "initial":
        await store.submit(lambda conn: (conn.execute("DELETE FROM session_event_tail"), conn.commit()) and None)
    return await store.fetch_session_event_watermark(STREAM)


async def test_reader_and_writer_give_the_same_rows(db):  # noqa: F811
    await seed(db)
    ids, sends = await db.submit(lambda conn: (
        [row[0] for row in conn.execute("SELECT event_id FROM session_event_tail WHERE stream_id=? ORDER BY event_id", (STREAM,))],
        [tuple(row) for row in conn.execute(
            "SELECT request_id,receipt_id,display_text FROM v2_send_receipts")]))
    assert sends
    seen = 0
    for after in (0, ids[len(ids) // 2], ids[-2], ids[-1]):
        for limit in (3, 500):
            for more in ({}, {"generation": "gen"}, {"generation": "unknown"}, *({"physical_send": send} for send in sends)):
                args = {"after_daemon_seq": after, "limit": limit, **more}
                expected = await db.fetch_session_event_tail_for_proof(STREAM, **args)
                assert await read(db, STREAM, **args) == expected, args
                seen += len(expected)
    assert seen > 100
    await db.submit(insert)
    [row] = await read(db, STREAM, after_daemon_seq=ids[-1], limit=500)
    assert row["text"] == BODY, "a read after a commit sees it"


async def test_split_messages_read_the_same_after_each_delivery(db, monkeypatch):  # noqa: F811
    """Only a message stored apart from its wire text needs the delivery table."""
    await seed(db)

    def split(conn):
        """Store each native TELL as its payload; its wire text stays in `raw`."""
        with conn:
            return conn.execute("""UPDATE session_event_tail SET event_json=json_set(event_json,'$.text','payload only')
                WHERE stream_id=? AND json_extract(event_json,'$.kind')='TELL'""", (STREAM,)).rowcount
    assert await db.submit(split) > 40
    lookups, original = [], db._history_deliveries

    def lookup(conn, shared):
        lookups.append(conn.history_reader)
        return original(conn, shared)
    monkeypatch.setattr(db, "_history_deliveries", lookup)
    args, answers = {"after_daemon_seq": 0, "limit": 500}, []
    for change in (None, "DELETE FROM v2_tell_deliveries WHERE tell_id='pad-3'",
                   "UPDATE v2_tell_deliveries SET reply=json_set(reply,'$.delivery.sender_verified',json('false')) WHERE tell_id='pad-4'"):
        if change:
            await db.submit(lambda conn: (conn.execute(change), conn.commit()) and None)
        expected = await db.fetch_session_event_tail_for_proof(STREAM, **args)
        assert await read(db, STREAM, **args) == expected
        answers.append([row["text"] for row in expected])
    assert lookups == [False, True] * 3
    wires = [sum(text.startswith("[from host-b:sender]") for text in texts) for texts in answers]
    assert wires[0] < wires[1] < wires[2], "a message without its proven peer shows its wire text"


@pytest.mark.parametrize("path", PATHS)
async def test_a_prompt_the_reader_finds_waits_for_the_writers_word(db, monkeypatch, path):  # noqa: F811
    watermark = await ready(db, path)
    await db.submit(insert)
    questions = asked(monkeypatch, db)
    async with held(db.submit):
        waiting = asyncio.create_task(ask(db, path, watermark, 3.0))
        await asyncio.sleep(0.3)
        assert not waiting.done()
    assert (await waiting)[0]
    assert [name for name, _ in questions] == ["reader", "writer"]


@contextlib.asynccontextmanager
async def pinned(store, monkeypatch):
    """The first history read keeps the rows it sees until the block ends."""
    monkeypatch.setattr(submission_events, "PROOF_READER_WAIT_S", 5)
    entered, release = threading.Event(), threading.Event()
    original = store.read_history

    async def read(fn, **options):
        def paused(conn):
            conn.execute("SELECT count(*) FROM session_event_tail").fetchone()
            entered.set()
            assert release.wait(20)
            return fn(conn)
        return await original(paused, **options)
    while store._history.active:  # its last read is still ending
        await asyncio.sleep(0.001)
    monkeypatch.setattr(store, "read_history", read)
    try:
        yield entered
    finally:
        release.set()


@pytest.mark.parametrize("path", PATHS)
async def test_a_second_equal_prompt_committed_a_moment_later_counts(db, monkeypatch, path):  # noqa: F811
    """`initial` needs its prompt exactly once; the other waits need that of SYSTEM context."""
    watermark = await ready(db, path)
    kind, text = ("USER", BODY) if path == "initial" else ("SYSTEM", RESERVED)
    await db.submit(lambda conn: insert(conn, text, kind))
    async with pinned(db, monkeypatch) as entered:
        waiting = asyncio.create_task(ask(db, path, watermark, 1.2, body=text))
        assert await asyncio.to_thread(entered.wait, 5)
        await db.submit(lambda conn: insert(conn, text, kind, key="second"))
    assert not (await waiting)[0]


@pytest.mark.parametrize("path", ["wait", "transcript", "pane", "send"])
async def test_a_rival_tell_committed_a_moment_later_takes_the_match_away(tmp_path, monkeypatch, path):
    """The only matching row is another sender's native TELL. With one delivery
    it shows its payload, with a second possible owner its whole wire text."""
    from claude_jsonl_norm import normalize_claude_jsonl_records
    from test_account_pool_control import OPERATOR
    from test_proof_tail_read import BODY as PAYLOAD, SENDER, WIRE
    from test_send_transcript_proof import _counted_world
    from v2_runtime import iso_now
    tmux, store, server, worker = await _counted_world(tmp_path, file_backed=True)()
    target, evidence, sent = worker["stream_id"], {}, []

    async def deliver(tell_id):
        await store.put_tell_delivery(tell_id, {"payload_digest": tell_id, "delivery": {
            **evidence, "tell_id": tell_id, "to_stream_id": target, "text": WIRE, "request_payload_hash": tell_id,
            "sender_verified": True, "sender_kind": "peer", "from_stream_id": SENDER, "sender_generation": "sender-gen"}})

    async def native_tell():
        host, session = target.split(":")
        current = await store.fetch_session(host, session)
        watermark = await store.fetch_session_event_watermark(target)
        [tell] = normalize_claude_jsonl_records(
            [{"type": "user", "message": {"content": WIRE}, "timestamp": iso_now()}], host=host, session_name=session)
        assert tell["kind"] == "TELL" and tell["text"] == PAYLOAD
        seq = await store.append_session_event(target, tell, identity="another-senders-tell", limit=500)
        evidence.update(proof_event_id=seq, proof_watermark=watermark, proof_watermark_state="reachable",
                        proof_session_created_at=current["created_at"], proof_generation=current["session_generation"])
        await deliver("fixture-tell")

    async def paste(name, text, *, on_enter=None, **options):
        """The send's own prompt never shows up."""
        sent.append(text)
        if on_enter is not None:
            on_enter(time.monotonic())
        await native_tell()

    async def proven():
        if path == "send":
            reply = await server.comms.send({"stream_id": target, "message": PAYLOAD, "request_id": "operator-one",
                                             "_auth_context": OPERATOR})
            assert sent == [PAYLOAD]
            return reply["submission_confirmed"]
        return (await ask(store, path, evidence["proof_watermark"], 1.2, stream=target, body=PAYLOAD))[0]
    monkeypatch.setattr(tmux, "paste", paste)
    try:
        if path != "send":
            await native_tell()
            assert await proven(), "one owner: the payload matches"
        async with pinned(store, monkeypatch) as entered:
            waiting = asyncio.create_task(proven())
            assert await asyncio.to_thread(entered.wait, 5)
            await deliver("second-owner")
        assert not await waiting
    finally:
        store.stop()


async def test_a_poll_never_joins_other_work_on_the_history_reader(db):  # noqa: F811
    watermark = await ready(db, "transcript")
    args = {"wait_s": 5, "after_daemon_seq": watermark, "limit": 500}
    async with held(db.read_history):
        started = time.monotonic()
        assert await asyncio.gather(*(db.read_session_event_tail_for_proof(STREAM, **args) for _ in range(8))) == [None] * 8
        assert time.monotonic() - started < 1
        page = asyncio.create_task(db.fetch_session_event_page(STREAM, before_daemon_seq=None, limit=10, history=True))
        await asyncio.sleep(0)
        assert len(db._history.queue) == 1
        assert await db.read_session_event_tail_for_proof(STREAM, **args) is None
    assert await page
    assert await read(db, STREAM, after_daemon_seq=watermark, limit=500) == []


async def test_a_poll_that_expires_while_the_connection_opens_does_not_run(db, monkeypatch):  # noqa: F811
    watermark = await ready(db, "transcript")
    opening, release, ran = threading.Event(), threading.Event(), []
    connect, snapshot = sqlite3.connect, db._proof_tail_snapshot

    def slow(name, *args, **options):
        if str(name).endswith("?mode=ro"):
            opening.set()
            assert release.wait(20)
        return connect(name, *args, **options)

    def tracked(*args, **options):
        read = snapshot(*args, **options)
        return functools.wraps(read)(lambda conn: ran.append(True) or read(conn))
    monkeypatch.setattr(sqlite3, "connect", slow)
    monkeypatch.setattr(db, "_proof_tail_snapshot", tracked)
    reading = asyncio.create_task(db.read_session_event_tail_for_proof(
        STREAM, wait_s=0.1, after_daemon_seq=watermark, limit=500))
    try:
        assert await asyncio.to_thread(opening.wait, 5)
        assert await reading is None
    finally:
        release.set()
    assert await db.fetch_session_event_page(STREAM, before_daemon_seq=None, limit=1, history=True)
    assert not ran


async def test_a_pane_read_past_the_limit_asks_the_writer_once(db, monkeypatch):  # noqa: F811
    watermark = await ready(db, "pane")
    questions = asked(monkeypatch, db)

    async def slow(self, name):
        await asyncio.sleep(0.1)
        return ""
    monkeypatch.setattr(Pane, "capture", slow)
    assert not (await ask(db, "pane", watermark, 0.05))[0]
    assert [name for name, _ in questions] == ["writer"]


@pytest.mark.parametrize("path", ["wait", "initial"])
async def test_a_stall_past_the_limit_still_ends_on_the_writer(db, monkeypatch, path):  # noqa: F811
    watermark = await ready(db, path)
    await db.submit(insert)

    async def behind(*args, **kwargs):
        time.sleep(1.0)  # the event loop itself is held up
        return []
    monkeypatch.setattr(db, "read_session_event_tail_for_proof", behind)
    assert (await ask(db, path, watermark, 0.8))[0]


@pytest.mark.parametrize("path", PATHS)
async def test_a_reader_that_never_sees_the_prompt_cannot_leave_it_unproved(db, monkeypatch, path):  # noqa: F811
    watermark = await ready(db, path)
    await db.submit(insert)

    async def behind(*args, **kwargs):
        return []
    monkeypatch.setattr(db, "read_session_event_tail_for_proof", behind)
    assert (await ask(db, path, watermark, 0.8))[0]


@pytest.mark.parametrize("path", PATHS)
async def test_a_write_still_queued_at_the_last_question_counts(db, path):  # noqa: F811
    watermark = await ready(db, path)
    async with held(db.submit) as release:
        waiting = asyncio.create_task(ask(db, path, watermark, 1.2))
        await asyncio.sleep(0)
        queued = asyncio.create_task(db.submit(insert))
        # After the last question is put: at the reserve, or at the limit.
        await asyncio.sleep((1.2 - RESERVE if path in ("wait", "initial") else 1.2) + 0.2)
        release.set()
        assert (await waiting)[0]
        await queued


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("trouble", ["busy", "failing"])
async def test_a_busy_or_failing_reader_hands_over_to_the_writer(db, monkeypatch, caplog, path, trouble):  # noqa: F811
    caplog.set_level(logging.WARNING, logger="chat_streamd_v2.store")
    watermark = await ready(db, path)
    await db.submit(insert)
    async with contextlib.AsyncExitStack() as stack:
        if trouble == "busy":
            await stack.enter_async_context(held(db.read_history))
        else:
            async def fail(*args, **kwargs):
                raise RuntimeError("fixture reader failure")
            monkeypatch.setattr(db, "read_history", fail)
        started = time.monotonic()
        assert (await ask(db, path, watermark, 2.0))[0]
        assert time.monotonic() - started < 1
        assert (await ask(db, path, watermark, 2.0))[0]
    warnings = [r for r in caplog.records if "proof read failed on the history reader" in r.message]
    assert len(warnings) == (trouble == "failing")


@pytest.mark.parametrize("path", PATHS)
async def test_the_last_question_goes_to_the_writer_with_time_left(db, monkeypatch, path):  # noqa: F811
    watermark = await ready(db, path)
    questions = asked(monkeypatch, db)
    found, limit = await ask(db, path, watermark, 1.5)
    assert not found
    who = [name for name, _ in questions]
    assert who[0] == "reader" and who[-1] == "writer"
    writer = [at for name, at in questions if name == "writer"]
    if path in ("wait", "initial"):
        # Their limit cuts a read off, so the writer is first asked well before it,
        # and polls go on at their pace until then.
        assert limit - writer[0] >= 0.2
        assert limit - writer[-1] <= 0.35
        assert max(at for name, at in questions if name == "reader") < writer[0]
    else:
        # Their last read starts at the limit and is never cut off.
        assert len(writer) == 1 and writer[0] >= limit


async def test_a_single_question_stays_on_the_writer(db, monkeypatch):  # noqa: F811
    watermark = await ready(db, "wait")
    questions = asked(monkeypatch, db)
    proof = DurableUserEventProof(db, local_host="host-a")
    await proof.lookup(STREAM, expected_text=BODY, watermark=EventWatermark(STREAM, watermark, "reachable"))
    await Comms(db, None, None)._submission_event_proven(STREAM, BODY, watermark)
    assert [name for name, _ in questions] == ["writer", "writer"]


async def test_a_real_send_reads_the_same_on_both(tmp_path):
    from test_account_pool_control import OPERATOR
    from test_send_transcript_proof import _counted_world
    _tmux, store, server, worker = await _counted_world(tmp_path, file_backed=True)()
    try:
        target = worker["stream_id"]
        reply = await server.comms.send({"stream_id": target, "message": "operator work",
                                         "request_id": "operator-one", "_auth_context": OPERATOR})
        assert reply["submission_confirmed"] is True, reply
        assert store._history_binding is not None
        send, *_ = await store.submit(lambda conn: [tuple(row) for row in conn.execute(
            "SELECT request_id,receipt_id,json_extract(meta_json,'$._input_proof.wire_text') FROM v2_send_receipts"
            " WHERE request_id='operator-one' AND json_type(meta_json,'$._input_proof')='object'")])
        for physical_send in (send, ("another", *send[1:]), None):
            args = {"after_daemon_seq": 0, "limit": 500, "physical_send": physical_send}
            expected = await store.fetch_session_event_tail_for_proof(target, **args)
            assert await read(store, target, **args) == expected
            kinds = [event["kind"] for event in expected]
            assert ("USER" in kinds) == (physical_send != ("another", *send[1:])), (physical_send, kinds)
    finally:
        store.stop()


async def test_a_store_without_a_reader_answers_none():
    store = Store()
    store.start()
    try:
        assert await store.read_session_event_tail_for_proof(STREAM, wait_s=1, after_daemon_seq=0, limit=5) is None
    finally:
        store.stop()


async def test_split_proof_reads_only_the_recipient_deliveries(db):  # noqa: F811
    from test_read_projection_deliveries import measure
    await seed(db)

    def split(conn):
        with conn:
            conn.execute("""UPDATE session_event_tail SET event_json=json_set(event_json,'$.text','payload only')
                WHERE stream_id=? AND json_extract(event_json,'$.kind')='TELL'""", (STREAM,))
            return conn.execute("""SELECT count(*) FROM v2_tell_deliveries
                WHERE json_extract(reply,'$.delivery.to_stream_id')=?""", (STREAM,)).fetchone()[0]
    count = await db.submit(split)
    args = dict(after_daemon_seq=0, limit=500)
    proof, _, rows = await measure(db, lambda: db.fetch_session_event_tail_for_proof(STREAM, **args))
    assert 0 < rows <= count
    assert await read(db, STREAM, **args) == proof


@pytest.mark.parametrize("extra", ["rival", "unattributed", "invalid"])
async def test_proof_snapshot_matches_full_lookup_with_uncertain_ownership(db, monkeypatch, extra):  # noqa: F811
    from tell_proof import ProjectionDeliveries

    await seed(db)

    def change(conn):
        with conn:
            conn.execute("""UPDATE session_event_tail SET event_json=json_set(event_json,'$.text','payload only')
                WHERE event_key='pad-3'""")
            row = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id='pad-3'").fetchone()
            payload = json.loads(row[0])
            payload["delivery"]["tell_id"] = "rival"
            value = {"rival": json.dumps(payload), "unattributed": '{"delivery":1}', "invalid": "{"}[extra]
            conn.execute("INSERT INTO v2_tell_deliveries VALUES('rival',?,1)", (value,))
    await db.submit(change)

    async def outcome():
        try:
            return await db.fetch_session_event_tail_for_proof(STREAM, after_daemon_seq=0, limit=500)
        except sqlite3.OperationalError as exc:
            return str(exc)

    actual = await outcome()
    monkeypatch.setattr(ProjectionDeliveries, "for_proof", lambda self, target: self)
    assert actual == await outcome()
    if extra == "invalid":
        assert actual == "malformed JSON"
    elif extra == "rival":
        assert any("[tell:pad-3]" in event["text"] for event in actual)
