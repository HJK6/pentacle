"""The active assignment reads and answers an operator request on its original thread."""

import asyncio
import hashlib

import pytest

import test_send_semantics
from sessions import VerbError
from store import Store, STREAM_TOKEN_HASH_VERSION
from test_assistant_composite_addressing import SEAT_B, SENDER, _run
from test_thread_direct import OPERATOR, prepare
from test_thread_leads import close
from test_thread_overlap import restart
from test_thread_record import APPEND, PENDING, STATUS, enable, opened, rpc
from test_thread_wiring import TOKEN, _socket

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
READ = "thread.read.v2"
ANSWER = "thread.answer.v2"


def seat(h, stream=SEAT_B):
    return dict(token_verified=True, stream_id=stream, session_generation=h.gen[stream])


async def save(h, identity, key="original", text="Question"):
    return await rpc(h, APPEND, thread_id=identity, request_id=key, input=text)


async def bind(h, identity, stream=SEAT_B):
    await rpc(h, "thread.lead.set", thread_id=identity, stream=stream)
    page = await rpc(h, "timeline", thread=identity, kind="thread_event")
    return max(e["pointer"]["sequence"] for e in page["entries"] if e["detail"] == "lead_set")


def reference(saved, sequence):
    return dict(thread_id=saved["thread_id"], original_request_id=saved["request_id"],
                assignment_sequence=sequence)


def answer(saved, sequence, message="Answer"):
    return dict(reference(saved, sequence), dispatch_id=saved["dispatch_id"], state="final", message=message)


async def status(h, saved):
    return await rpc(h, STATUS, thread_id=saved["thread_id"], request_id="lookup",
                     original_request_id=saved["request_id"])


@pytest.mark.parametrize("reason", [None, " ", "A follow-up is due"])
def test_final_answer_settles_temporary_wake(tmp_path, monkeypatch, reason):
    from test_thread_wake import decide, events, FUTURE, show
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        await decide(h, identity, "defer", "wait", due_at=FUTURE)
        first = await save(h, identity)
        second = await save(h, identity, "another")
        sequence = await bind(h, identity)
        await rpc(h, ANSWER, seat(h), request_id="early", **answer(first, sequence))
        assert (await show(h, identity))["state"] == "open"
        fields = answer(second, sequence)
        if reason is not None:
            fields["stay_active_reason"] = reason
        result = await rpc(h, ANSWER, seat(h), request_id="last", **fields)
        assert result["state"] == "answered"
        current = await show(h, identity)
        if reason and reason.strip():
            assert current["state"] == "open"
            assert (await events(h, identity))[-1][1]["reason"] == reason
            assert (await rpc(h, ANSWER, seat(h), request_id="duplicate", **fields))["duplicate"]
            with pytest.raises(VerbError, match="conflict"):
                await rpc(h, ANSWER, seat(h), request_id="changed", **dict(fields, stay_active_reason="changed"))
        else:
            assert current["state"] == "parked" and current["return"]["missing_reason"]
            assert sum(bool(d.get("missing_reason")) for _, d in await events(h, identity)) == 1
        assert (await status(h, second))["state"] == "answered"

    _run(tmp_path, journey, front_desk=True)


def test_scheduled_deferral_reuses_the_lead_after_two_wakes_and_restart(tmp_path, monkeypatch):
    from test_thread_wake import decide, events, FUTURE, show
    from thread_reply_duty import return_due

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "ledger.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        h.composite.thread_ledger = ledger
        identity = await opened(h)
        await enable(h)
        sequence = await bind(h, identity)
        await decide(h, identity, "defer", "wait", due_at=FUTURE)
        other = await opened(h, "Other work")
        with pytest.raises(VerbError, match="thread_lead_seat_busy"):
            await bind(h, other)
        for key in ("first-wake", "second-wake"):
            saved = await save(h, identity, key)
            assert (await show(h, identity))["lead"] == {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
            await return_due(h.composite)
            result = await rpc(h, ANSWER, seat(h), request_id="settle-" + key, **answer(saved, sequence))
            assert result["state"] == "answered"
            parked = await show(h, identity)
            assert parked["state"] == "parked" and parked["lead"] is None
            assert parked["return"]["due_at"].startswith("2099-01-01")
            h.composite.thread_ledger, _ = await restart(h, h.ledger)
        assert sum(d.get("missing_reason", False) for _, d in await events(h, identity)) == 2
        # Only the separate open discussion with no lead needs staffing.
        alerts = await h.store.read_feature(lambda c: c.execute(
            "SELECT notice_id FROM v2_outbound_notices WHERE notice_id LIKE 'thread-help:assignment:%'").fetchall())
        assert len(alerts) == 1 and alerts[0][0].startswith(f"thread-help:assignment:{other}:")

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("mapped_lane", [False, True])
def test_only_previously_delivered_request_can_settle_while_deferred(tmp_path, monkeypatch, mapped_lane):
    from test_outbound_notices import _DelayedUserProof
    from test_thread_wake import decide, events, FUTURE, show
    from test_thread_work_notice import drain, notices
    from thread_reply_duty import return_due

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        if mapped_lane:
            from test_thread_lane_continuity import mapped
            _, sequence = await mapped(h)
            identity = h.thread
        else:
            ledger, _ = await prepare(h)
            h.composite.thread_ledger = ledger
            identity = await opened(h)
            await enable(h)
            sequence = await bind(h, identity)
        in_flight = await save(h, identity, "in-flight")
        await return_due(h.composite)
        proof = h.comms.submission_proof = _DelayedUserProof()
        await drain(h)
        proof.landed = True
        await drain(h)
        assert (await notices(h))[0]["delivered_at"]
        undispatched = await save(h, identity, "undispatched")
        await return_due(h.composite)
        assert len(await notices(h)) == 2
        await decide(h, identity, "defer", "wait", due_at=FUTURE)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 1
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, READ, seat(h), request_id="parked-read", **reference(in_flight, sequence))
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, ANSWER, seat(h), request_id="wrong-request", **answer(undispatched, sequence))
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, ANSWER, seat(h, SENDER), request_id="wrong-seat", **answer(in_flight, sequence))
        fields = dict(answer(in_flight, sequence), stay_active_reason="A follow-up")
        with pytest.raises(VerbError, match="thread_reply_invalid"):
            await rpc(h, ANSWER, seat(h), request_id="wrong-dispatch", **dict(fields, dispatch_id="wrong"))
        result = await rpc(h, ANSWER, seat(h), request_id="in-flight-final", **fields)
        assert result["state"] == "answered"
        assert (await rpc(h, ANSWER, seat(h), request_id="replayed-final", **fields))["duplicate"]
        assert (await status(h, undispatched))["state"] == "saved"
        assert (await show(h, identity))["state"] == "parked"
        assert [op for op, _ in await events(h, identity)] == ["parked"]

    _run(tmp_path, journey, front_desk=True)


def test_no_lead_then_assigned_socket_reads_and_answers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await prepare(h)
        identity = await opened(h)
        await enable(h)
        text = "  Original\n" + "Long message " * 200
        saved = await save(h, identity, text=text)
        assert (await status(h, saved))["state"] == "saved"
        await enable(h, "off")
        server = h.server
        server.host, server.binds, server.port = "127.0.0.1", ["127.0.0.1"], 0
        assert await h.store.grant_stream_token(
            *SEAT_B.split(":"), hashlib.sha256(TOKEN.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION
        ) == "ok"
        url = "ws://127.0.0.1:" + str(await server.bind())
        try:
            async with _socket(url, seat=SEAT_B) as lead:
                refused = await lead("thread_ledger." + READ, "no-lead", **reference(saved, 1))
                assert refused.get("error_code") == "thread_lead_unverified", refused
                sequence = await bind(h, identity)
                ref = reference(saved, sequence)
                view = await lead("thread_ledger." + READ, "read", **ref)
                assert view.get("type") == "thread_ledger.thread.read.v2.ok", view
                assert view["input"] == text and view["dispatch_id"] == saved["dispatch_id"]
                assert view["request_id"] == "read" and view["state"] == "saved"
                assert all(view[k] == v for k, v in ref.items())
                message = "  Final\n" + "First reply " * 100
                fields = answer(saved, sequence, message)
                reply = await lead("thread_ledger." + ANSWER, "publish", **fields)
                assert reply.get("type") == "thread_ledger.thread.answer.v2.ok", reply
                assert all(reply[k] == v for k, v in ref.items())
                assert reply["request_id"] == "publish" and reply["state"] == "answered"
                assert reply["dispatch_id"] == saved["dispatch_id"] and not reply["duplicate"]
                assert reply["publication_key"] and reply["event_id"]
                again = await lead("thread_ledger." + ANSWER, "replay", **fields)
                assert again == dict(reply, request_id="replay", duplicate=True)
                closed = await lead("thread_ledger." + READ, "closed", **ref)
                assert closed["error_code"] == "thread_request_settled" and "input" not in closed
                assert (await status(h, saved))["state"] == "answered"
                await filing.tick()
                history = await rpc(h, "timeline", thread=identity, full=True)
                assert [e["text"] for e in history["entries"] if e.get("request_id") == "original"] == [message, text]
                assert all(value is not None for entry in history["entries"] for value in entry.values())
                assert not (await rpc(h, PENDING, thread_id=identity, request_id="list"))["pending"]
                assert not h.tmux.inputs
                await close(h, seat(h))
                revoked = await lead("thread_ledger." + ANSWER, "revoked", **fields)
                assert revoked.get("error_code") and "event_id" not in revoked
        finally:
            await server.close()

    _run(tmp_path, journey, front_desk=True)


async def assigned(h):
    ledger, _ = await prepare(h)
    identity = await opened(h)
    await enable(h)
    item = await save(h, identity)
    sequence = await bind(h, identity)
    return ledger, item, sequence


def test_exact_request_history_and_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "thread.db")))

    async def journey(h):
        ledger, item, seq = await assigned(h)
        identity = item["thread_id"]
        a, b = await asyncio.gather(save(h, identity, "second", "Two"), save(h, identity, "third", "Three"))
        await rpc(h, "setting.set", name="thread.lead.publish.mode", value="post")
        for progress in (True, False):
            await rpc(h, "thread.post", seat(h), thread_id=identity, key=str(progress), message="Note", status=progress)
        assert (await status(h, item))["state"] == "saved"
        for fields in (dict(state="acknowledged"), dict(state="progress"), dict(message="  "),
                       dict(dispatch_id=a["dispatch_id"]), dict(original_request_id="third"),
                       dict(original_request_id="missing"), dict(assignment_sequence=True),
                       dict(thread_id=await opened(h, "Elsewhere")), dict(status=True)):
            with pytest.raises(VerbError):
                await rpc(h, ANSWER, seat(h), request_id="wrong", **(answer(item, seq) | fields))
        await enable(h, "off")
        ledger, _ = await restart(h, ledger)
        cursor, rows = {}, []
        for i in range(12):
            page = await rpc(h, READ, seat(h), request_id=f"page-{i}", limit=1, **reference(item, seq), **cursor)
            assert page["input"] == "Question"
            if not page["entries"]:
                assert page["next_key"] is None
                break
            rows.extend(page["entries"])
            cursor = {"after_key": page["next_key"]}
        else:
            pytest.fail("paging never ended")
        assert sorted(r["text"] for r in rows if r.get("request_id")) == ["Question", "Three", "Two"]
        assert [r["text"] for r in rows if r["entry_kind"] == "publication"] == ["Note", "Note"]
        for bad in (dict(limit=0), dict(limit=101), dict(after_key=["bad"]), dict(request_id="original"),
                    dict(original_request_id="x" * 129), dict(assignment_sequence=seq + 1)):
            with pytest.raises(VerbError):
                await rpc(h, READ, seat(h), **(dict(reference(item, seq), request_id="read") | bad))
        first, second = await asyncio.gather(*(
            rpc(h, ANSWER, seat(h), request_id="finish-" + x["request_id"], **answer(x, seq, text))
            for x, text in ((b, "Third"), (item, "First"))))
        assert first["event_id"] != second["event_id"]
        ledger, _ = await restart(h, ledger)
        assert await rpc(h, ANSWER, seat(h), request_id="again", **answer(item, seq, "First")) == dict(
            second, request_id="again", duplicate=True)
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, ANSWER, seat(h), request_id="change", **answer(item, seq, "Different"))
        assert (await status(h, a))["state"] == "saved"
        await rpc(h, "rebuild")
        view = await rpc(h, READ, seat(h), request_id="get", **reference(a, seq))
        assert view["input"] == "Two"
        replies = {e["request_id"]: e["text"] for e in view["entries"]
                   if e["entry_kind"] == "publication" and e.get("request_id")}
        assert replies == {"original": "First", "third": "Third"}
        assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("answer_first", [True, False])
def test_assignment_and_final_commit_in_writer_order(tmp_path, monkeypatch, answer_first):
    import threading
    import thread_lead_publish
    import thread_leads

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "race.db")))

    async def journey(h):
        ledger, item, seq = await assigned(h)
        identity = item["thread_id"]
        entered, resume = threading.Event(), threading.Event()
        queued = asyncio.Event()
        original = ledger.write
        module, name = (thread_lead_publish, "record") if answer_first else (thread_leads, "write_lead_set")
        native = getattr(module, name)

        def hold(conn, *args, **kwargs):
            assert conn.in_transaction
            result = native(conn, *args, **kwargs)
            entered.set()
            assert resume.wait(5)
            return result

        async def observe(fn, **kwargs):
            if entered.is_set():
                queued.set()
            return await original(fn, **kwargs)

        async def finish():
            return await rpc(h, ANSWER, seat(h), request_id="old", **answer(item, seq))

        async def change():
            return await bind(h, identity, SENDER)

        with monkeypatch.context() as patch:
            patch.setattr(module, name, hold)
            patch.setattr(ledger, "write", observe)
            first, second = (finish, change) if answer_first else (change, finish)
            task = asyncio.create_task(first())
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                other = asyncio.create_task(second())
                await asyncio.wait_for(queued.wait(), 3)
            finally:
                resume.set()
            result = await task
            if answer_first:
                assert result["state"] == "answered"
                new_seq = await other
            else:
                new_seq = result
                with pytest.raises(VerbError, match="thread_lead_unverified"):
                    await other
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await finish()
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, READ, seat(h), request_id="read", **reference(item, seq))
        if answer_first:
            with pytest.raises(VerbError):
                await rpc(h, ANSWER, seat(h, SENDER), request_id="new", **answer(item, new_seq))
        else:
            view = await rpc(h, READ, seat(h, SENDER), request_id="read", **reference(item, new_seq))
            assert view["input"] == "Question"
            await rpc(h, ANSWER, seat(h, SENDER), request_id="new", **answer(item, new_seq))
        assert (await status(h, item))["state"] == "answered"
        history = await rpc(h, "timeline", thread=identity, full=True)
        final, = [row for row in history["entries"] if row["entry_kind"] == "publication"]
        assert final["author"] == (SEAT_B if answer_first else SENDER)
        assert final["request_id"] == "original"

    _run(tmp_path, journey, front_desk=True)


def test_assignment_reuse_generation_and_source_revocation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, item, seq = await assigned(h)
        identity = item["thread_id"]

        async def denied(auth, sequence, code):
            for action, fields in ((READ, reference(item, sequence)), (ANSWER, answer(item, sequence))):
                with pytest.raises(VerbError, match=code):
                    await rpc(h, action, auth, request_id="attempt", **fields)

        for actor in (OPERATOR, seat(h, SENDER), dict(seat(h), session_generation="stale"),
                      dict(seat(h), scoped_principal=True), dict(seat(h), dot_principal=True)):
            await denied(actor, seq, "thread_lead_unverified")
        await bind(h, identity, SENDER)
        fresh = await bind(h, identity)
        assert fresh > seq
        await denied(seat(h), seq, "thread_lead_unverified")
        ledger.public_append_standing_checker = lambda *_: True
        await denied(seat(h), fresh, "unauthorized")
        ledger.public_append_standing_checker = None
        await rpc(h, ANSWER, seat(h), request_id="publish", **answer(item, fresh))
        ledger.public_append_standing_checker = lambda *_: True
        await denied(seat(h), fresh, "unauthorized")
        with pytest.raises(VerbError, match="unauthorized"):
            await rpc(h, "timeline", thread=identity, kind="publication", full=True)
        ledger.public_append_standing_checker = None
        await close(h, seat(h))
        await denied(seat(h), fresh, "thread_lead_unverified")

    _run(tmp_path, journey, front_desk=True)


def test_security_stop_and_atomic_rollback(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, item, seq = await assigned(h)

        def abort(conn):
            with conn:
                conn.execute("""CREATE TRIGGER refuse_resolution BEFORE UPDATE OF answered_by_event_id
                    ON v2_assistant_composite_routes BEGIN SELECT RAISE(ABORT,'rollback-test'); END""")

        await ledger.write(abort)
        with pytest.raises(sqlite3.IntegrityError, match="rollback-test"):
            await rpc(h, ANSWER, seat(h), request_id="publish", **answer(item, seq))
        assert (await status(h, item))["state"] == "saved"

        def stop(conn):
            with conn:
                assert not conn.execute("SELECT 1 FROM v2_assistant_composite_publications WHERE dispatch_id=?",
                                        (item["dispatch_id"],)).fetchone()
                assert conn.execute("SELECT count(*) FROM session_event_tail WHERE stream_id=?",
                                    ("thread:" + item["thread_id"],)).fetchone()[0] == 1
                conn.execute("DROP TRIGGER refuse_resolution")
                conn.execute("""UPDATE v2_assistant_composite_routes SET error_code='thread_work_security_refused'
                    WHERE dispatch_id=?""", (item["dispatch_id"],))

        await ledger.write(stop)
        for action, fields in ((READ, reference(item, seq)), (ANSWER, answer(item, seq))):
            with pytest.raises(VerbError, match="thread_work_security_refused"):
                await rpc(h, action, seat(h), request_id="stop", **fields)
        assert (await status(h, item))["state"] == "saved"
        page = await rpc(h, "timeline", thread=item["thread_id"], full=True)
        assert [e["text"] for e in page["entries"] if e.get("request_id")] == ["Question"]
        other = await save(h, item["thread_id"], "other", "Unrelated")
        view = await rpc(h, READ, seat(h), request_id="read", **reference(other, seq))
        history = await rpc(h, "timeline", seat(h), thread=item["thread_id"], full=True)
        for result in (view, history):
            assert [e["text"] for e in result["entries"] if e.get("request_id")] == ["Unrelated"]
        assert {r["request_id"] for r in (await rpc(
            h, PENDING, thread_id=item["thread_id"], request_id="list"))["pending"]} == {"original", "other"}


    _run(tmp_path, journey, front_desk=True)


def test_exact_ids_and_utf8_limits(tmp_path, monkeypatch):
    import server

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(server, "WS_MAX_SIZE", 4096)

    async def journey(h):
        _, item, seq = await assigned(h)
        identity = item["thread_id"]
        message = "é" * 2048
        key = "x" * 128
        for invalid, code in ((message + "!", "thread_message_too_large"),
                              ("\ud800", "thread_message_invalid"), ("\t", "thread_direct_input_required")):
            with pytest.raises(VerbError, match=code):
                await save(h, identity, key, invalid)
            with pytest.raises(VerbError, match=code):
                await rpc(h, ANSWER, seat(h), request_id="fail", **answer(item, seq, invalid))
        with pytest.raises(VerbError, match="thread_direct_request_invalid"):
            await save(h, identity, key + "1")
        saved = await save(h, identity, key, message)
        second = await save(h, identity, "second", message)
        for invalid in (" " + key, key + "x", "", key.upper(), True):
            with pytest.raises(VerbError):
                await rpc(h, ANSWER, seat(h), request_id="fail",
                          **(answer(saved, seq) | {"original_request_id": invalid}))
        page = await rpc(h, READ, seat(h), request_id="r" * 128, **reference(saved, seq))
        assert page["input"] == message and page["original_request_id"] == key
        assert len(page["entries"]) == 1 and page["next_key"]
        next_page = await rpc(h, READ, seat(h), request_id="next", after_key=page["next_key"],
                              **reference(saved, seq))
        assert {p["entries"][0]["request_id"] for p in (page, next_page)} == {key, second["request_id"]}
        reply = await rpc(h, ANSWER, seat(h), request_id="a" * 128, **answer(saved, seq, message))
        assert reply["state"] == "answered"
        assert (await status(h, item))["state"] == "saved"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("stop_history", [True, False])
def test_authority_rechecked_after_read_snapshot(tmp_path, monkeypatch, stop_history):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, item, seq = await assigned(h)
        other = await save(h, item["thread_id"], "other", "Unrelated")
        read = h.store.read_feature

        def stop(conn):
            with conn:
                conn.execute("""UPDATE v2_assistant_composite_routes SET error_code='thread_work_security_refused'
                    WHERE dispatch_id=?""", (other["dispatch_id"],))

        async def reassign(fn, **kwargs):
            result = await read(fn, **kwargs)
            if kwargs.get("slow") and isinstance(result, dict) and result.get("input") == "Question":
                if stop_history:
                    await ledger.write(stop)
                else:
                    await bind(h, item["thread_id"], SENDER)
            return result

        monkeypatch.setattr(h.store, "read_feature", reassign)
        code = "thread_ledger_source_unavailable" if stop_history else "thread_lead_unverified"
        with pytest.raises(VerbError, match=code):
            await rpc(h, READ, seat(h), request_id="read", **reference(item, seq))

    _run(tmp_path, journey, front_desk=True)


def test_retained_requests_and_first_final_win(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    from retention import EventSchema, ensure_archive_table, initialize_history_pair

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "history.db")))

    async def journey(h):
        ledger, item, seq = await assigned(h)
        identity = item["thread_id"]
        other = await save(h, identity, "other", "Other")

        def archive(conn):
            initialize_history_pair(conn)
            conn.commit()
            schema = EventSchema(conn)
            assert conn.history_archive_path.is_relative_to(tmp_path)
            ensure_archive_table(conn.history_archive_path, schema.create_sql, schema.table)
            events = conn.execute("SELECT * FROM session_event_tail WHERE stream_id=?",
                                  ("thread:" + identity,)).fetchall()
            columns = ",".join(events[0].keys())
            marks = ",".join("?" for _ in events[0])
            with closing(sqlite3.connect(conn.history_archive_path)) as db, db:
                db.executemany(f"INSERT INTO session_event_tail ({columns}) VALUES ({marks})", events)
            with conn:
                conn.executemany("DELETE FROM session_event_tail WHERE event_id=?",
                                 [(e["event_id"],) for e in events])

        await ledger.write(archive)
        ledger, _ = await restart(h, ledger)
        view = await rpc(h, READ, seat(h), request_id="read", **reference(item, seq))
        assert view["input"] == "Question"
        messages = ("First", "Second")
        results = await asyncio.gather(*(
            rpc(h, ANSWER, seat(h), request_id=text, **answer(item, seq, text)) for text in messages
        ), return_exceptions=True)
        winner, = [r for r in results if isinstance(r, dict)]
        loser, = [r for r in results if isinstance(r, VerbError)]
        assert "thread_reply_conflict" in str(loser)
        assert winner["state"] == "answered" and not winner["duplicate"]
        with pytest.raises(VerbError, match="thread_public_append_request_conflict"):
            await rpc(h, "tag.remove", subject="publication:" + winner["publication_key"],
                      stream="thread:" + identity, tag="thread:" + identity)
        await ledger.write(archive)
        ledger, _ = await restart(h, ledger)
        replay = await rpc(h, ANSWER, seat(h), request_id="again", **answer(item, seq, winner["request_id"]))
        assert replay == dict(winner, request_id="again", duplicate=True)
        page = await rpc(h, READ, seat(h), request_id="read", **reference(other, seq))
        assert [r["text"] for r in page["entries"] if r["entry_kind"] == "publication"] == [winner["request_id"]]

        def remove_receipt(conn):
            with conn:
                conn.execute("DELETE FROM v2_send_receipts WHERE request_id='other'")

        await ledger.write(remove_receipt)
        for action, fields in ((READ, reference(other, seq)), (ANSWER, answer(other, seq))):
            with pytest.raises(VerbError, match="thread_ledger_source_unavailable"):
                await rpc(h, action, seat(h), request_id="missing", **fields)
        assert (await status(h, other))["state"] == "saved"

    _run(tmp_path, journey, front_desk=True)
