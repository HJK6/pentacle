"""Proof polls read off the writer; only the writer may leave a prompt unproved."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time

import pytest

import comms as comms_module
from comms import Comms, _TranscriptProof
from store import Store
from submission_events import DurableUserEventProof, EventWatermark
from test_history_delivery_revision import STREAM, db, seed  # noqa: F401 - db is a fixture
from test_read_projection_deliveries import BIRTH

pytestmark = pytest.mark.asyncio
BODY = "a prompt of its own"
RESERVE = 0.5


def insert(conn, text=BODY):
    with conn:
        return conn.execute(
            "INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,event_ts,recorded_at)"
            " VALUES(?,?,?,?,?,1)",
            (STREAM, BIRTH, text, json.dumps({"kind": "USER", "stream_id": STREAM, "text": text}), BIRTH)).lastrowid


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


async def ask(store, path, watermark, limit):
    """Each wait for proof that polls, as (proven, its limit)."""
    proof, comms = DurableUserEventProof(store, local_host="host-a"), Comms(store, None, None)
    started = time.monotonic()
    if path == "wait":
        found = (await proof.wait(STREAM, expected_text=BODY, timeout_s=limit,
                                  watermark=EventWatermark(STREAM, watermark, "reachable"))).proven
    elif path == "initial":
        found = (await proof.wait_for_initial_user_event(STREAM, expected_text=BODY, timeout_s=limit)).proven
    elif path == "transcript":
        found = await comms._transcript_evidence(STREAM, BODY, watermark, _TranscriptProof(deadline=started + limit))
    else:
        comms_module.SUBMISSION_EVIDENCE_TIMEOUT_S, saved = limit, comms_module.SUBMISSION_EVIDENCE_TIMEOUT_S
        try:
            found = await comms._submission_evidence(Pane(), "proof", BODY, "claude", baseline="",
                                                     stream_id=STREAM, watermark=watermark)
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
                assert await db.read_session_event_tail_for_proof(STREAM, wait_s=10, **args) == expected, args
                seen += len(expected)
    assert seen > 100
    await db.submit(insert)
    [row] = await db.read_session_event_tail_for_proof(STREAM, wait_s=10, after_daemon_seq=ids[-1], limit=500)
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
        assert await db.read_session_event_tail_for_proof(STREAM, wait_s=10, **args) == expected
        answers.append([row["text"] for row in expected])
    assert lookups == [False, True] * 3
    wires = [sum(text.startswith("[from host-b:sender]") for text in texts) for texts in answers]
    assert wires[0] < wires[1] < wires[2], "a message without its proven peer shows its wire text"


@pytest.mark.parametrize("path", PATHS)
async def test_a_committed_prompt_is_proven_while_the_writer_is_busy(db, path):  # noqa: F811
    watermark = await ready(db, path)
    await db.submit(insert)
    async with held(db.submit):
        found, limit = await asyncio.wait_for(ask(db, path, watermark, 2.0), 4)
    assert found and time.monotonic() < limit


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
        # Their limit cuts a read off, so the writer is first asked well before it.
        assert limit - writer[0] >= RESERVE - 0.15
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
            assert await store.read_session_event_tail_for_proof(target, wait_s=10, **args) == expected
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
