"""Exercise the public operator boundary, including restarts between native turns."""

import asyncio
import pytest
import test_send_semantics
from store import Store
from test_assistant_composite_addressing import SEAT_B, _run
from test_thread_direct import OPERATOR, prepare, install_transcript, native_event
from test_thread_public_filing import turn
from test_thread_overlap import restart

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.mark.parametrize("mode", ["same", "restart", "restart-delivered", "same-body"])
def test_serial_composite(tmp_path, monkeypatch, mode):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "pair.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        a = await turn(h, SEAT_B, "first")
        b = dict(a, request_id="second", input="Two\nlines")

        if mode == "same-body":
            b["input"] = a["input"]

        async def send(arg):
            return await ledger.request("thread.append.v1", arg, OPERATOR)

        async def status(arg):
            return await ledger.request(
                "thread.append.status",
                dict(
                    thread_id=arg["thread_id"],
                    request_id="read-" + arg["request_id"],
                    original_request_id=arg["request_id"],
                ),
                OPERATOR,
            )

        def counts(c):
            return tuple(
                c.execute(
                    "SELECT count(*) FROM " + table + " WHERE stream_id=?", (ledger.composite_stream,)
                ).fetchone()[0]
                for table in (
                    "session_event_tail",
                    "v2_assistant_composite_routes",
                    "v2_assistant_composite_publications",
                )
            )

        def effects(c):
            return counts(c), tuple(
                c.execute("SELECT count(*) FROM " + table).fetchone()[0]
                for table in (
                    "v2_assistant_classification_passes",
                    "v2_outbound_notices",
                    "v2_thread_lead_returns",
                    "sessions",
                )
            )

        before = await h.store.read_feature(effects)
        activity = ledger.composite.activity_snapshot()
        from unittest.mock import Mock

        summary = Mock(wraps=ledger.composite._advance_summary)
        monkeypatch.setattr(ledger.composite, "_advance_summary", summary)
        assert (await status(a))["state"] == "unknown"
        first, second = await asyncio.gather(send(a), send(b))
        assert first["state"] == second["state"] == "admitted"
        assert first["dispatch_id"] != second["dispatch_id"]
        assert await send(a) == first
        with pytest.raises(ValueError, match="conflict"):
            await send(dict(a, input="Other"))
        with pytest.raises(ValueError, match="pending"):
            await ledger.request("thread.append", dict(a, request_id="legacy"), OPERATOR)
        assert h.inputs_at(SEAT_B) == 0
        if mode == "restart":
            ledger, filing = await restart(h, ledger)
        await filing.tick()
        assert h.inputs_at(SEAT_B) == 1
        if mode == "restart-delivered":
            ledger, filing = await restart(h, ledger)
        assert (await status(a))["state"] == "delivered"
        assert (await status(b))["state"] == "admitted"
        await filing.tick()
        assert h.inputs_at(SEAT_B) == 1
        for args in (a, b):
            await native_event(h, SEAT_B, "Final " + args["input"], "assistant", "answer-" + args["request_id"])
            await filing.tick()
            await filing.tick()
            assert (await status(args))["state"] == "answered"
            assert h.inputs_at(SEAT_B) == 2
        for check in ("reconnect", "restart", "rebuild"):
            if check == "restart":
                ledger, filing = await restart(h, ledger)
            if check == "rebuild":
                await ledger.request("rebuild", {}, OPERATOR)
            await filing.tick()
            for args in (a, b):
                result = await ledger.request("timeline", {"thread": args["thread_id"], "full": True}, OPERATOR)
                entries = [e for e in result["entries"] if e["entry_kind"] != "thread_event"]
                assert not any(e["subject_kind"].startswith("direct") for e in entries)
                own = [e for e in entries if e.get("request_id") == args["request_id"]]
                assert [e["text"] for e in own] == ["Final " + args["input"], args["input"]]
                assert (await send(args))["state"] == "answered"
            assert h.inputs_at(SEAT_B) == 2
            assert await h.store.read_feature(effects) == before
            summary.assert_not_called()
            assert ledger.composite.activity_snapshot() == activity
            assert (
                await h.store.claim_assistant_composite_route(stream_id=ledger.composite_stream, owner="ordinary")
                is None
            )

    _run(tmp_path, journey, front_desk=True)


def test_overview(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        a = await turn(h, SEAT_B, "first")
        view = await ledger.request("thread.list", {"overview": True, "include_context": True}, OPERATOR)
        (row,) = view["threads"]
        assert "revision" not in row and row["last_visible_at"] and "waiting" not in row
        detail = await ledger.request(
            "thread.show", {"thread_id": a["thread_id"], "include_context": True}, OPERATOR
        )
        assert detail["append_protocol"] == "composite_v1"
        assert detail["append_target"] == a["expected_lead"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("mode", ["handoff", "retry", "lost-wake", "bypass", "different-lead"])
def test_dispatch_fences(tmp_path, monkeypatch, mode):
    from test_assistant_composite_addressing import SENDER
    from test_thread_registry import command
    import thread_composite

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "pair.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        a = await turn(h, SEAT_B, "first")
        b = dict(a, request_id="second", input="Other")

        async def send(args):
            return await ledger.request("thread.append.v1", args, OPERATOR)

        async def status(args):
            return (
                await ledger.request(
                    "thread.append.status",
                    dict(
                        thread_id=args["thread_id"],
                        request_id="read-" + args["request_id"],
                        original_request_id=args["request_id"],
                    ),
                    OPERATOR,
                )
            )["state"]

        await send(a)
        if mode == "bypass":
            with pytest.raises(Exception, match="thread_public_append_request_conflict"):
                await h.server._on_send(
                    {
                        "stream_id": SEAT_B,
                        "request_id": a["request_id"],
                        "text": a["input"],
                        "_auth_context": OPERATOR,
                    }
                )
            assert h.inputs_at(SEAT_B) == 0
            return
        if mode == "retry":
            await command(h, "lead.clear", a["thread_id"])
            await filing.tick()
            assert await status(a) == "not_delivered"
            await command(h, "lead.set", a["thread_id"], stream=SEAT_B)
            assert (await send(a))["state"] == "not_delivered"
            retry = dict(a, retry_of="first", request_id="second")
            results = await asyncio.gather(
                send(retry), send(dict(retry, request_id="third")), send(a), return_exceptions=True
            )
            assert isinstance(results[1], ValueError) and results[0]["state"] == "admitted"
            assert results[2]["state"] == "not_delivered"
            await filing.tick()
            assert h.inputs_at(SEAT_B) == 1
            return
        await filing.tick()
        if mode == "handoff":
            await command(h, "lead.clear", a["thread_id"])
            b = await turn(h, SEAT_B, "another-thread")
        if mode == "different-lead":
            b = await turn(h, SENDER, "independent-thread")
        await send(b)
        await filing.tick()
        assert h.inputs_at(SEAT_B) == 1
        if mode == "different-lead":
            assert h.inputs_at(SENDER) == 1 and await status(b) == "delivered"
            return
        assert await status(b) == "admitted"
        await native_event(h, SEAT_B, "Answer one", "assistant", "answer-one")
        if mode == "lost-wake":

            async def offline(_ledger):
                pass

            with monkeypatch.context() as patch:
                patch.setattr(thread_composite, "dispatch", offline)
                await filing.tick()
                assert await status(a) == "answered" and h.inputs_at(SEAT_B) == 1
            ledger, filing = await restart(h, ledger)
        await filing.tick()
        assert await status(a) == "answered" and await status(b) == "delivered"
        assert h.inputs_at(SEAT_B) == 2
        await native_event(h, SEAT_B, "Answer two", "assistant", "answer-two")
        await filing.tick()
        assert await status(b) == "answered"

    _run(tmp_path, journey, front_desk=True)


def test_two_sockets_and_reconnect(tmp_path, monkeypatch):
    from _shared import operator_auth
    from test_thread_wiring import _socket

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        a = await turn(h, SEAT_B, "socket-a")
        b = dict(a, request_id="socket-b", input="Second\n" + "b" * 225)
        server = h.server
        server.host, server.binds, server.port = "127.0.0.1", ["127.0.0.1"], 0
        reg = server.operator_credential_registry = operator_auth.OperatorCredentialRegistry(tmp_path / "ops.json")
        desktop, mobile = reg.issue("pentacle")[1], reg.issue("pentacle-mobile")[1]
        url = "ws://127.0.0.1:" + str(await server.bind())
        try:
            async with _socket(url, credential=desktop) as web, _socket(url, credential=mobile) as phone:
                show = await web(
                    "thread_ledger.thread.show", "show", thread_id=a["thread_id"], include_context=True
                )
                assert show.get("append_protocol") == "composite_v1", show
                assert show["append_target"] == a["expected_lead"]

                async def send(client, arg):
                    payload = dict(arg)
                    return await client("thread_ledger.thread.append.v1", payload.pop("request_id"), **payload)

                for client, arg in ((web, a), (phone, b)):
                    response = await send(client, arg)
                    assert response.get("state") == "admitted", response
                await filing.tick()
                assert h.inputs_at(SEAT_B) == 1
                await native_event(h, SEAT_B, "First final", "assistant", "answer-first")
                await filing.tick()
                assert h.inputs_at(SEAT_B) == 2
                await native_event(h, SEAT_B, "Second final", "assistant", "answer-second")
                await filing.tick()
            for cred, arg in ((desktop, a), (mobile, b)):
                async with _socket(url, credential=cred) as client:
                    result = await client(
                        "thread_ledger.thread.append.status",
                        "status-id",
                        original_request_id=arg["request_id"],
                        thread_id=arg["thread_id"],
                    )
                    assert result.get("state") == "answered" and result["request_id"] == "status-id", result
                    assert result["original_request_id"] == arg["request_id"]
                    page = await client("thread_ledger.timeline", "read", thread=a["thread_id"], full=True)
                    assert [e["text"] for e in page["entries"] if e.get("request_id")] == [
                        "Second final",
                        "First final",
                        b["input"],
                        a["input"],
                    ]
            assert h.inputs_at(SEAT_B) == 2
        finally:
            await server.close()

    _run(tmp_path, journey, front_desk=True)


def test_overview_batch(tmp_path, monkeypatch):
    from test_thread_registry import opened
    import thread_organization

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        counts = []
        last = 0
        for count in (1, 10, 50):
            for i in range(count - last):
                await opened(h, "Example " + str(count) + "/" + str(i))

            def trace(c):
                selects = []
                c.set_trace_callback(
                    lambda sql: selects.append(sql) if sql.lstrip().upper().startswith(("WITH", "SELECT")) else None
                )
                try:
                    result = thread_organization.overview(
                        c, ledger.composite_stream, None, OPERATOR["operator_principal"], None
                    )
                    assert len(result["threads"]) == count
                    assert not any("revision" in row for row in result["threads"])
                finally:
                    c.set_trace_callback(None)
                return len(selects)

            counts.append(await h.store.read_feature(trace))
            last = count
        print("overview SELECTs at 1,10,50", counts)
        assert 0 < counts[0] == counts[1] == counts[2] <= 10

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize(
    "case",
    [
        "claims",
        "archive",
        "uncertain",
        "inflight",
        "missing-receipt",
        "missing-event",
        "missing-owner",
        "rollback",
        "stream-read",
    ],
)
def test_recovery_boundaries(tmp_path, monkeypatch, case):
    import sqlite3
    from contextlib import closing
    from retention import EventSchema, ensure_archive_table, initialize_history_pair
    import thread_tags as tags

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "pair.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        a = await turn(h, SEAT_B, "one")

        async def send(arg, actor=OPERATOR):
            return await ledger.request("thread.append.v1", arg, actor)

        async def status():
            return await ledger.request(
                "thread.append.status",
                dict(request_id="check", original_request_id="one", thread_id=a["thread_id"]),
                OPERATOR,
            )

        if case == "rollback":

            def abort(conn):
                with conn:
                    conn.execute("""CREATE TRIGGER abort_turn BEFORE INSERT ON v2_thread_tags
                        WHEN NEW.subject_kind='operator_message' BEGIN SELECT RAISE(ABORT,'rollback-test'); END""")

            await ledger.write(abort)
            with pytest.raises(sqlite3.IntegrityError, match="rollback-test"):
                await send(a)
            assert (await status())["state"] == "unknown"
            assert await h.receipts("thread:" + a["thread_id"]) == (0, 0)
            assert not await h.store.read_feature(
                lambda c: c.execute("SELECT 1 FROM session_event_tail WHERE stream_id LIKE 'thread:%'").fetchone()
            )
            return
        first = await send(a)
        if case == "claims":
            from test_assistant_composite_addressing import SENDER

            other = await turn(h, SENDER, "other")
            with pytest.raises(ValueError, match="unauthorized"):
                await send(dict(other, request_id="one"))
            with pytest.raises(ValueError, match="unauthorized"):
                await send(a, dict(OPERATOR, operator_principal="operator:other"))
            with pytest.raises(ValueError, match="conflict"):
                await send(dict(a, expected_lead=other["expected_lead"]))
            with pytest.raises(ValueError, match="stale"):
                await send(dict(a, request_id="stale", expected_lead=other["expected_lead"]))
            with pytest.raises(ValueError, match="invalid"):
                await send(dict(a, stream_id=ledger.composite_stream))
            assert (
                await h.store.claim_assistant_composite_route(
                    stream_id="thread:" + a["thread_id"], owner="ordinary"
                )
                is None
            )
            return
        if case == "stream-read":
            with pytest.raises(ValueError, match="thread_target_invalid"):
                await ledger.request("timeline", {"stream": "thread:" + a["thread_id"]}, OPERATOR)
            return
        if case.startswith("missing-"):
            if case == "missing-owner":
                await filing.tick()
                await send(dict(a, request_id="two", input="Next"))

            def remove(conn):
                with conn:
                    if case == "missing-owner":
                        conn.execute("DELETE FROM v2_thread_public_appends WHERE request_id='one'")
                    elif case == "missing-event":
                        conn.execute("DELETE FROM session_event_tail WHERE stream_id LIKE 'thread:%'")
                    else:
                        conn.execute("DELETE FROM v2_send_receipts WHERE request_id='one'")

            await ledger.write(remove)
            state = "delivered" if case == "missing-owner" else "admitted"
            reply = await status()
            assert reply["state"] == state and reply["dispatch_id"] == first["dispatch_id"]
            if case == "missing-receipt":
                assert await h.receipts() == (0, 0)
            await filing.tick()
            assert h.inputs_at(SEAT_B) == int(case == "missing-owner")
            return
        if case == "uncertain":

            async def interrupted(name, text, **kwargs):
                await kwargs["before_body"]()
                raise asyncio.CancelledError()

            with monkeypatch.context() as patch:
                patch.setattr(h.tmux, "paste", interrupted)
                with pytest.raises(asyncio.CancelledError):
                    await filing.tick()
            ledger, filing = await restart(h, ledger)
            await filing.tick()
            assert (await status())["state"] == "admitted"
            assert await send(a) == first
            assert h.inputs_at(SEAT_B) == 0
            return
        if case == "inflight":
            paste = h.tmux.paste

            async def overlap(name, text, **kwargs):
                assert (await send(dict(a, request_id="two", input="Next")))["state"] == "admitted"
                await paste(name, text, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(h.tmux, "paste", overlap)
                await asyncio.wait_for(filing.tick(), 5)
            assert h.inputs_at(SEAT_B) == 1
            reopened = await ledger.request("timeline", {"thread": a["thread_id"], "full": True}, OPERATOR)
            assert [row["text"] for row in reopened["entries"] if row.get("request_id")] == ["Next", a["input"]]
            await native_event(h, SEAT_B, "Answer", "assistant", "first-final")
            await filing.tick()
            assert h.inputs_at(SEAT_B) == 2
            return
        await filing.tick()
        await native_event(h, SEAT_B, "Answer", "assistant", "answer")

        def archive(conn):
            initialize_history_pair(conn)
            conn.commit()
            schema = EventSchema(conn)
            ensure_archive_table(conn.history_archive_path, schema.create_sql, schema.table)
            assert conn.history_archive_path.is_relative_to(tmp_path)
            events = conn.execute(
                "SELECT * FROM session_event_tail WHERE stream_id IN (?,?)", (SEAT_B, "thread:" + a["thread_id"])
            ).fetchall()
            assert events
            with closing(sqlite3.connect(conn.history_archive_path)) as db, db:
                db.executemany(
                    "INSERT INTO session_event_tail ("
                    + ",".join(events[0].keys())
                    + ") VALUES ("
                    + ",".join("?" for _ in events[0])
                    + ")",
                    events,
                )
            with conn:
                conn.executemany(
                    "DELETE FROM session_event_tail WHERE event_id=?", [(e["event_id"],) for e in events]
                )

        await ledger.write(archive)
        ledger, filing = await restart(h, ledger)
        await filing.tick()
        assert (await status())["state"] == "answered"
        await ledger.request("rebuild", {}, OPERATOR)
        page = await ledger.request("timeline", dict(thread=a["thread_id"], full=True), OPERATOR)
        assert [r["text"] for r in page["entries"] if r.get("request_id")] == ["Answer", a["input"]]
        assert not await h.store.read_feature(lambda c: tags.resolve(c, "direct_message", "one", SEAT_B), slow=True)
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("phase", ["admitted", "landed", "filed"])
def test_pending_merge_never_redirects_a_route(tmp_path, monkeypatch, phase):
    from test_assistant_composite_addressing import SENDER
    from test_thread_registry import command

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        a = await turn(h, SEAT_B, "original")
        other = await turn(h, SENDER, "other")
        await ledger.request("thread.append.v1", a, OPERATOR)
        if phase != "admitted":
            await filing.tick()
        if phase == "filed":
            await filing.tick()
        # The close check catches the unsaved input first. The reply itself must still block an unchecked merge.
        with pytest.raises(ValueError, match="thread_close_unsettled: .*messages not saved"):
            await command(h, "merge.preview", a["thread_id"], survivor_id=other["thread_id"])
        await h.store.put("thread.close.check", "off")
        with pytest.raises(ValueError, match="thread_pending_reply"):
            await command(h, "merge.preview", a["thread_id"], survivor_id=other["thread_id"])
        await filing.tick()
        await native_event(h, SEAT_B, "First final", "assistant", "answer")
        await filing.tick()
        assert (await ledger.request("thread.append.v1", a, OPERATOR))["state"] == "answered"
        assert h.inputs_at(SEAT_B) == 1 and h.inputs_at(SENDER) == 0

    _run(tmp_path, journey, front_desk=True)


def _historical_cap_writer(append, case):
    """Produce the old receipt shape and its negative controls before persistence."""
    import json

    async def original_writer(**kwargs):
        meta = json.loads(kwargs["meta_json"])
        if case != "marked-armed":
            meta.pop("pool_input_not_started", None)
        if case == "missing-refusal":
            meta.pop("pool_refusal")
        if case == "missing-phase":
            meta["pool_refusal"].pop("phase")
        if case == "missing-confirmation":
            meta["pool_refusal"].pop("submission_confirmed")
        if case == "wrong-body":
            kwargs["display_text"] = "Different"
        if case == "wrong-actor":
            kwargs["actor_stream_id"] = "operator:other"
        if case == "wrong-phase":
            meta["pool_refusal"]["phase"] = "enter_failed"
        if case == "false-marker":
            meta["pool_input_not_started"] = False
        if case == "proof":
            meta["_input_proof"] = {"proof_event_id": 12}
        if case == "contradiction":
            meta["pool_refusal"]["submission_confirmed"] = True
        if case == "wrong-claim":
            meta["_thread_public_append"]["generation"] = "other"
        if case == "wrong-receipt":
            kwargs["receipt_id"] = "other"
        if case in ("attempt", "missing-attempts"):
            kwargs["attempts"] = 1 if case == "attempt" else None
        kwargs["meta_json"] = json.dumps(meta)
        if case == "extra":
            await append(**kwargs)
        return await append(**kwargs)

    return original_writer


@pytest.mark.parametrize("case", [
    "new", "missing-marker", "queued", "legacy", "armed", "fence", "other-refusal", "wrong-phase", "false-marker",
    "attempt", "missing-attempts", "proof", "contradiction", "wrong-claim", "wrong-receipt", "extra",
    "missing-phase", "missing-refusal", "missing-confirmation", "wrong-body", "wrong-actor", "marked-armed",
])
def test_composite_cap_refusal(tmp_path, monkeypatch, case):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from provider_accounts import AccountError
    from thread_composite import ThreadLedgerDispatcher

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "pair.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        first = await turn(h, SEAT_B, "first")

        async def send(args):
            return await ledger.request("thread.append.v1", args, OPERATOR)

        async def status():
            return (await ledger.request(
                "thread.append.status",
                dict(thread_id=first["thread_id"], request_id="read", original_request_id="first"),
                OPERATOR,
            ))["state"]

        def history(conn):
            return [dict(row) for row in conn.execute(
                """SELECT state, delivery, attempts, submission_confirmed, reason, meta_json, receipt_id
                FROM v2_send_receipts WHERE to_stream_id=? AND request_id='first' ORDER BY rowid""", (SEAT_B,)
            )]

        if case != "legacy":
            assert (await send(first))["state"] == "admitted"
        if case == "queued":
            successor = dict(first, request_id="second", input="Independent question")
            assert (await send(successor))["state"] == "admitted"
        code = "pool_blocked" if case == "other-refusal" else "pool_at_cap"
        refusal = AccountError(code, submission_confirmed=False, delivery="not_landed",
                               do_not_retry=True, queued_for_redelivery=False)
        pool = SimpleNamespace(
            maintenance_row=h.store.fetch_session,
            cap_ingress=AsyncMock(side_effect=refusal),
            record_pool_input_refusal=AsyncMock(),
        )
        with monkeypatch.context() as patch:
            patch.setattr(h.comms, "account_runtime", pool, raising=False)
            if case == "legacy":
                assert (await ledger.request("thread.append", first, OPERATOR))["state"] == "unresolved"
                replay = AsyncMock(wraps=h.comms.send)
                patch.setattr(h.comms, "send", replay)
                assert (await ledger.request("thread.append", first, OPERATOR))["state"] == "unresolved"
                replay.assert_not_awaited()
                assert h.inputs_at(SEAT_B) == 0
                return
            if case != "new":
                # Lose the first observation. Only the shipped dispatch sweep may settle it.
                patch.setattr(ThreadLedgerDispatcher, "observe", lambda self, conn: None)
                patch.setattr(h.store, "append_send_receipt", _historical_cap_writer(h.store.append_send_receipt, case))
            await filing.tick()
        pool.cap_ingress.assert_awaited_once()
        receipts = await h.store.read_feature(history)
        assert receipts[0]["state"] == "accepted"
        refused = receipts[-1]
        assert refused["reason"] == code and refused["state"] == refused["delivery"] == "not_landed"
        meta = json.loads(refused["meta_json"])
        if case == "new":
            assert meta.get("pool_input_not_started") is True
            assert await status() == "not_delivered"
        else:
            assert await status() == "admitted"
            if case not in ("false-marker", "marked-armed"):
                assert "pool_input_not_started" not in meta
        ledger, filing = await restart(h, ledger)
        if case in ("armed", "marked-armed", "fence"):

            def hold(conn):
                with conn:
                    if case != "fence":
                        conn.execute("UPDATE v2_thread_public_appends SET send_attempted=1 WHERE request_id='first'")
                    else:
                        conn.execute("""INSERT INTO v2_thread_public_send_fences
                            (request_id,thread_id,lock_device,lock_inode) VALUES ('first',?,1,1)""",
                            (first["thread_id"],))

            await ledger.write(hold)
        await filing.tick()
        if case not in ("new", "missing-marker", "queued"):
            assert await status() == "admitted"
            assert h.inputs_at(SEAT_B) == 0
            return
        assert len(receipts) == 2 and receipts[0]["receipt_id"] == refused["receipt_id"]
        assert refused["attempts"] == 0 and not refused["submission_confirmed"]
        assert meta["pool_refusal"]["phase"] == "not_started"
        assert await status() == "not_delivered"
        assert (await send(first))["state"] == "not_delivered"
        await filing.tick()
        assert await h.store.read_feature(history) == receipts
        if case == "queued":
            assert (await send(successor))["state"] == "delivered"
            assert h.inputs_at(SEAT_B) == 1
            return
        assert h.inputs_at(SEAT_B) == 0
        retry = dict(first, request_id="retry", retry_of="first")
        assert (await send(retry))["state"] == "admitted"
        with pytest.raises(ValueError, match="conflict"):
            await send(dict(retry, request_id="duplicate"))
        await filing.tick()
        await filing.tick()
        assert h.inputs_at(SEAT_B) == 1
        assert (await send(retry))["state"] == "delivered"
        assert await status() == "not_delivered"
        assert await h.store.read_feature(history) == receipts

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["guard", "armed", "missing-marker", "conflicting-proof", "wrong-watermark"])
def test_composite_cap_after_watermark(tmp_path, monkeypatch, case):
    import json
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from provider_accounts import AccountError
    from thread_public_append import recover_send_fences

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "pair.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        first = await turn(h, SEAT_B, "first")
        second = dict(first, request_id="second", input="Independent question")

        async def status(args):
            return (await ledger.request("thread.append.status", dict(
                thread_id=args["thread_id"], request_id="read-" + args["request_id"],
                original_request_id=args["request_id"]), OPERATOR))["state"]

        def history(conn):
            return [dict(row) for row in conn.execute(
                "SELECT * FROM v2_send_receipts WHERE to_stream_id=? AND request_id='first' ORDER BY rowid",
                (SEAT_B,),
            )]

        for args in (first, second):
            assert (await ledger.request("thread.append.v1", args, OPERATOR))["state"] == "admitted"
        refusal = AccountError("pool_at_cap", submission_confirmed=False, delivery="not_landed",
                               do_not_retry=True, queued_for_redelivery=False)

        @asynccontextmanager
        async def guard(row, **kwargs):
            assert kwargs["claim"] and kwargs["phase"] == "not_started"
            if case != "armed":
                raise refusal
            yield

        async def interrupt_after_arm(name, text, **kwargs):
            await kwargs["before_body"]()
            raise refusal

        runtime = SimpleNamespace(maintenance_row=h.store.fetch_session, cap_ingress=AsyncMock(return_value=None),
                                  before_input=AsyncMock(), input_guard=guard, record_pool_input_refusal=AsyncMock())
        append = h.store.append_send_receipt

        async def write(**kwargs):
            if kwargs["state"] == "not_landed":
                meta = json.loads(kwargs["meta_json"])
                if case == "missing-marker":
                    meta.pop("pool_input_not_started")
                if case == "conflicting-proof":
                    meta["_input_proof"]["proof_event_id"] = 77
                if case == "wrong-watermark":
                    meta["_input_proof"]["proof_watermark"] += 1
                kwargs["meta_json"] = json.dumps(meta)
            return await append(**kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(h.comms, "account_runtime", runtime, raising=False)
            patch.setattr(h.store, "append_send_receipt", write)
            # Hold recovery until the dispatcher's first observation sees the fence.
            scheduled = Mock()
            patch.setattr(ledger, "schedule_public_fence_recovery", scheduled)
            if case == "armed":
                patch.setattr(h.tmux, "paste", interrupt_after_arm)
            await filing.tick()
        runtime.cap_ingress.assert_awaited_once()
        runtime.record_pool_input_refusal.assert_awaited_once()
        scheduled.assert_called_once()
        assert await status(first) == "admitted" and h.inputs_at(SEAT_B) == 0
        fenced = await h.store.read_feature(lambda c: c.execute(
            """SELECT p.send_attempted, f.receiver_receipt FROM v2_thread_public_appends p
            JOIN v2_thread_public_send_fences f USING(request_id) WHERE p.request_id='first'"""
        ).fetchone())
        assert fenced["send_attempted"] == 1
        rows = await h.store.read_feature(history)
        assert fenced["receiver_receipt"] == (rows[0]["receipt_id"] if case == "armed" else "")
        assert len(rows) == 3 and len({r["receipt_id"] for r in rows}) == 1
        assert [r["state"] for r in rows[:2]] == ["accepted", "accepted"]
        proof = json.loads(rows[1]["meta_json"])["_input_proof"]
        assert "proof_watermark" in proof and not proof.get("proof_event_id")
        terminal = json.loads(rows[-1]["meta_json"])
        if case == "armed":
            assert rows[-1]["state"] == "accepted" and "pool_input_not_started" not in terminal
        else:
            assert rows[-1]["reason"] == "pool_at_cap" and rows[-1]["state"] == "not_landed"
            assert rows[-1]["attempts"] is None and terminal["pool_refusal"]["phase"] == "not_started"
            if case == "guard":
                assert terminal["_input_proof"] == proof
            if case != "missing-marker":
                assert terminal["pool_input_not_started"] is True
        assert await recover_send_fences(ledger) == int(case == "armed")
        await filing.tick()
        assert h.inputs_at(SEAT_B) == 0
        assert await status(first) == ("not_delivered" if case == "guard" else "admitted")
        await filing.tick()
        assert await h.store.read_feature(history) == rows
        assert h.inputs_at(SEAT_B) == int(case == "guard")
        assert await status(second) == ("delivered" if case == "guard" else "admitted")

    _run(tmp_path, journey, front_desk=True)


def test_timeline_marks_only_an_operators_undelivered_message(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SENDER
    from test_thread_evolution import decide
    from test_thread_record import enable
    from test_thread_registry import command

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "pair.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        first = await turn(h, SEAT_B, "first")
        tid = first["thread_id"]

        async def timeline(auth=OPERATOR, **args):
            return await ledger.request("timeline", {"thread": tid, "full": True, **args}, auth)

        async def marked(auth=OPERATOR, **args):
            page = await timeline(auth, **args)
            assert all(row.get("delivery", "not_delivered") == "not_delivered" for row in page["entries"])
            return [row["subject_id"] for row in page["entries"] if "delivery" in row]

        async def send(key, **args):
            return (await ledger.request("thread.append.v1", dict(first, request_id=key, **args), OPERATOR))["state"]

        async def change(value, key):
            def update(conn):
                with conn:
                    conn.execute(f"UPDATE v2_assistant_composite_routes SET {value} WHERE input_identity=?", (key,))
            await ledger.write(update)

        assert await send("first") == "admitted"
        assert await marked() == []
        await command(h, "lead.clear", tid)
        await filing.tick()
        assert await send("first") == "not_delivered"
        await command(h, "lead.set", tid, stream=SEAT_B)
        changes = await h.store.submit(lambda conn: conn.total_changes)
        assert await marked() == ["first"]
        assert await h.store.submit(lambda conn: conn.total_changes) == changes

        # The same words under another ID carry only their own state.
        assert await send("second") == "admitted"
        assert await marked() == ["first"]
        await filing.tick()
        assert await send("second") == "delivered"
        assert await marked() == ["first"]
        await native_event(h, SEAT_B, "Final", "assistant", "answer-second")
        await filing.tick()
        assert await send("second") == "answered"
        assert await marked() == ["first"]
        assert await send("third") == "admitted"
        await filing.tick()

        await change("error_code='failed_after_delivery'", "third")
        assert await send("third") == "failed_after_delivery"
        assert await marked() == ["first"]

        # Every page of the walk marks the same single row.
        seen, key = [], None
        while True:
            page = await timeline(limit=1, **({"after_key": key} if key else {}))
            seen += [row["subject_id"] for row in page["entries"] if "delivery" in row]
            if not (key := page["next_key"]):
                break
        assert seen == ["first"]

        assert await marked(dict(OPERATOR, operator_principal="operator:other")) == ["first"]
        assert await marked(dict(OPERATOR, scope={"stream": "other:assistant"})) == []
        await change("actor_stream_id='scoped:other'", "first")
        assert await marked() == []
        await change("actor_stream_id='operator:fixture'", "first")
        assert await marked(full=False) == []
        reader = {"token_verified": True, "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]}
        assert await marked(reader) == []

        # A merged thread's message keeps its mark in the surviving thread.
        await h.store.put("thread.close.check", "off")  # Deliberately merge undelivered work.
        other = await turn(h, SENDER, "other")
        assert (await ledger.request("thread.append.v1", other, OPERATOR))["state"] == "admitted"
        await command(h, "lead.clear", other["thread_id"])
        await filing.tick()
        target = await command(h, "show", tid)
        await decide(h, "merge", other["thread_id"], "combine", survivor_id=tid,
                     expected_survivor_revision=target["revision"])
        assert await marked() == ["other", "first"]
        ledger.public_append_standing_checker = lambda conn, source: source == other["thread_id"]
        assert "other" in [row["subject_id"] for row in (await timeline())["entries"]]
        assert "other" not in await marked()
        ledger.public_append_standing_checker = lambda conn, source: False

        # A message the thread itself owns has no undelivered state.
        await enable(h)
        saved = await ledger.request("thread.append.v2", {"thread_id": tid, "request_id": "owned", "input": "Kept"},
                                     OPERATOR)
        assert saved["state"] == "saved"
        assert await marked() == ["other", "first"]
        await change("delivery_state='failed'", "owned")
        assert await marked() == ["other", "first"]

    _run(tmp_path, journey, front_desk=True)


def test_a_thread_is_not_served_as_a_chat(tmp_path, monkeypatch):
    """A thread's events are stored under its name. Even a session of that name does not give them out."""
    from test_advisor_rule_forward import operator
    from test_thread_start import clients

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        args = await turn(h, SEAT_B, "visit")
        await ledger.request("thread.append.v1", args, OPERATOR)
        await filing.tick()
        await native_event(h, SEAT_B, "Final answer", "assistant", "answer")
        await filing.tick()
        await filing.tick()
        stored = await h.store.read_feature(lambda conn: [tuple(row) for row in conn.execute(
            """SELECT json_extract(event_json,'$.text'),session_created_at FROM session_event_tail
               WHERE stream_id=? ORDER BY event_id""", ("thread:" + args["thread_id"],))])
        assert [text for text, _ in stored] == [args["input"], "Final answer"]
        await h.store.open_session("thread", args["thread_id"], provider="composite", created_at=stored[0][1])
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as client:
            page = await client.rpc("request_stream_events", stream_id="thread:" + args["thread_id"])
            assert (page["type"], page.get("error_code")) == ("request_stream_events.error", "unknown_session")
            assert (await client.rpc("request_stream_events", stream_id=SEAT_B))["events"]

    _run(tmp_path, journey, front_desk=True)
