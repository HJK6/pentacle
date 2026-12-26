"""Recover a public first message by operation ID, even if no thread ID reached the writer."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from _shared import operator_auth
import test_send_semantics
from store import Store
from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import _run
from test_thread_direct import prepare
from test_thread_overlap import restart
from test_thread_record import enable, opened

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
START = "thread_ledger.thread.start.v2"
STATUS = "thread_ledger.thread.start.status.v2"
PENDING = "thread_ledger.thread.pending.v2"
KEY = "first-op"
BODY = "  Full question\n" + "長い文 " * 200


@asynccontextmanager
async def clients(h, tmp_path):
    server = h.server
    server.host, server.binds, server.port = "127.0.0.1", ["127.0.0.1"], 0
    registry = server.operator_credential_registry = operator_auth.OperatorCredentialRegistry(tmp_path / "ops.json")
    desktop = registry.issue("pentacle")
    phone = registry.issue("pentacle-mobile")
    await server.bind()
    try:
        yield desktop, phone
    finally:
        await server.close()


def test_empty_overview_only_advertises_public_start_when_authorized(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SEAT_A
    from test_thread_answer import seat
    from test_thread_record import rpc

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        await enable(h, "off")
        async with clients(h, tmp_path) as ((_, sender), (_, phone)):
            for device in (sender, phone):
                async with operator(h, device) as client:
                    async def overview():
                        return await client.rpc("thread_ledger.thread.list", overview=True, include_context=True)

                    assert "start_protocol" not in await overview()
                    await enable(h)
                    available = await overview()
                    assert available.get("start_protocol") == "composite_v2", available
                    assert available["threads"] == []
                    assert "start_protocol" not in await client.rpc("thread_ledger.thread.list")
                    assert "start_protocol" not in await rpc(h, "thread.list", seat(h, SEAT_A), overview=True,
                                                             include_context=True)
                    await enable(h, "off")
                    assert "start_protocol" not in await overview()

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("mobile_first", [False, True])
def test_lost_first_reply_then_lookup_only(tmp_path, monkeypatch, mobile_first):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "start.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h, "off")
        async with clients(h, tmp_path) as devices:
            actor, sender = devices[int(mobile_first)]
            _, reader = devices[int(not mobile_first)]
            async with operator(h, sender) as writer:
                off = await writer.rpc(START, request_id=KEY, input=BODY)
                assert off.get("error_code") == "thread_append_v2_disabled", off
                missing = await writer.rpc(STATUS, request_id="before", original_request_id=KEY)
                assert missing == dict(type=STATUS + ".ok", request_id="before",
                                       original_request_id=KEY, state="unknown")
                await enable(h)
                committed = asyncio.Event()
                request = ledger.request

                async def observe(action, args, auth):
                    result = await request(action, args, auth)
                    if action == "thread.start.v2":
                        committed.set()
                    return result

                monkeypatch.setattr(ledger, "request", observe)
                await writer.send(dict(type=START, request_id=KEY, input=BODY))
                await asyncio.wait_for(committed.wait(), 5)
                # Close without receiving an acknowledgment or a thread ID.
            if mobile_first:
                await ledger.write(lambda conn: archive_user(conn, tmp_path))
            ledger, filing = await restart(h, ledger)
            await enable(h, "off")
            async with operator(h, reader) as peer:
                status = await peer.rpc(STATUS, request_id="after", original_request_id=KEY)
                assert status.get("state") == "saved", status
                thread = status["thread_id"]
                expected = dict(thread_id=thread, state="saved", dispatch_id=status["dispatch_id"])
                assert status == dict(type=STATUS + ".ok", request_id="after", original_request_id=KEY, **expected)
                pending = await peer.rpc(PENDING, thread_id=thread)
                assert pending.get("pending") == [dict(request_id=KEY, **expected)], pending
                page = await peer.rpc("thread_ledger.timeline", thread=thread, full=True)
                assert [row["text"] for row in page["entries"] if row.get("request_id")] == [BODY]
                opened, = [row for row in page["entries"] if row["detail"] == "opened"]
                assert opened["author"] == "operator:" + actor and opened["pointer"]["actor_generation"] is None
                denied = await peer.rpc(START, request_id=KEY, input=BODY)
                assert "error_code" in denied and "thread_id" not in denied
            async with operator(h, sender) as writer:
                assert await writer.rpc(START, request_id=KEY, input=BODY) == dict(
                    type=START + ".ok", request_id=KEY, **expected)
                changed = await writer.rpc(START, request_id=KEY, input=BODY.rstrip())
                assert changed.get("error_code") == "thread_public_append_request_conflict"
                assert len((await writer.rpc("thread_ledger.thread.list"))["threads"]) == 1
            await filing.tick()
            assert await h.receipts() == (1, 1)
            assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)


def archive_user(conn, tmp_path):
    from contextlib import closing
    import sqlite3
    from retention import EventSchema, ensure_archive_table, initialize_history_pair

    initialize_history_pair(conn)
    conn.commit()
    schema = EventSchema(conn)
    assert conn.history_archive_path.is_relative_to(tmp_path)
    ensure_archive_table(conn.history_archive_path, schema.create_sql, schema.table)
    event, = conn.execute("SELECT * FROM session_event_tail WHERE stream_id LIKE 'thread:%'").fetchall()
    columns = ",".join(event.keys())
    marks = ",".join("?" for _ in event)
    with closing(sqlite3.connect(conn.history_archive_path)) as db, db:
        db.execute(f"INSERT INTO session_event_tail ({columns}) VALUES ({marks})", event)
    with conn:
        conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (event["event_id"],))


@pytest.mark.parametrize("start", [True, False])
def test_composite_send_cannot_reuse_public_operation(tmp_path, monkeypatch, start):
    from test_thread_record import opened

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h)
        identity = await opened(h)
        async with clients(h, tmp_path) as (web, _):
            async with operator(h, web[1]) as writer:
                async def legacy(request, optimistic):
                    return await writer.rpc("send", to_stream_id=ledger.composite_stream, text="Saved",
                                            request_id=request, optimistic_id=optimistic)

                async def public(key):
                    if start:
                        return await writer.rpc(START, request_id=key, input="Saved")
                    return await writer.rpc("thread_ledger.thread.append.v2", thread_id=identity,
                                            request_id=key, input="Saved")

                first = await public(KEY)
                assert first.get("state") == "saved", first
                for request, optimistic in ((KEY, KEY), ("rotated", KEY), (KEY, "different")):
                    denied = await legacy(request, optimistic)
                    assert "error_code" in denied and "receipt_id" not in denied, denied
                assert await h.receipts() == (1, 1)
                assert not h.tmux.inputs
                assert not await h.store.read_feature(lambda c: c.execute(
                    "SELECT 1 FROM session_event_tail WHERE stream_id=? AND json_extract(event_json,'$.kind')='USER'",
                    (ledger.composite_stream,)).fetchone())
                old = await legacy("old-request", "old-message")
                assert old["action_committed"]
                again = await legacy("old-request", "old-message")
                assert again["assistant_composite"]["duplicate"] and again["receipt_id"] == old["receipt_id"]
                for key in ("old-request", "old-message"):
                    denied = await public(key)
                    assert denied.get("error_code") == "thread_public_append_request_conflict", denied
                    assert (await writer.rpc(STATUS, original_request_id=key))["state"] == "unknown"
                assert "error_code" in await legacy(KEY, "old-message")
                assert await h.receipts() == (2, 2)
                assert len((await writer.rpc("thread_ledger.thread.list"))["threads"]) == 1 + int(start)
                assert await h.store.read_feature(lambda c: c.execute(
                    "SELECT COUNT(*) FROM v2_assistant_composite_routes").fetchone()[0]) == 2

    _run(tmp_path, journey, front_desk=True)


def test_same_composite_history_lookup_cost(tmp_path, monkeypatch):
    import thread_record
    from test_thread_record import APPEND, opened, rpc

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "cost.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h)
        identity = await opened(h)

        def seed(conn):
            with conn:
                conn.executemany("""INSERT INTO v2_assistant_composite_routes
                    (route_id,stream_id,input_identity,input_request_id,body,payload_digest,routing_state,
                     actor_stream_id,created_at,updated_at)
                    VALUES (?,?,?,?,'old','digest','resolved','operator:other','stamp','stamp')""",
                    ((f"route{i}", ledger.composite_stream, f"user{i}", f"request{i}") for i in range(10000)))

        await ledger.write(seed)
        calls = []
        probes = []
        history_query = thread_record.history_query

        def measured(conn, *args, **kwargs):
            # Count VM work in the actual lookup, independent of machine speed.
            probes.append(True)
            conn.set_progress_handler(lambda: calls.append(1), 100)
            try:
                return history_query(conn, *args, **kwargs)
            finally:
                conn.set_progress_handler(None, 0)

        monkeypatch.setattr(thread_record, "history_query", measured)
        saved = await rpc(h, APPEND, thread_id=identity, request_id=KEY, input=BODY)
        assert saved["state"] == "saved"
        assert probes and len(calls) < 100, len(calls)

    _run(tmp_path, journey, front_desk=True)


def test_no_partial_open_or_work_on_interruption(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    import thread_registry
    import thread_record

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "atomic.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h)
        async with clients(h, tmp_path) as ((credential, sender), _):
            async with operator(h, sender) as client:
                original = thread_registry.request
                linked = thread_record.Destination.link

                def denied_open(conn, action, auth):
                    assert action == "thread.open" and conn.in_transaction
                    raise ValueError("thread_ledger_unauthorized")

                def not_visible():
                    with closing(sqlite3.connect((tmp_path / "atomic.db").as_uri() + "?mode=ro", uri=True)) as db:
                        empty(db)

                def fail_open(conn, *args, **kwargs):
                    original(conn, *args, **kwargs)
                    assert conn.in_transaction and conn.execute("SELECT 1 FROM v2_threads").fetchone()
                    not_visible()
                    raise ValueError("interrupted_after_open")

                def fail_link(self, conn, dispatch):
                    linked(self, conn, dispatch)
                    assert conn.in_transaction and conn.execute("SELECT 1 FROM v2_send_receipts").fetchone()
                    not_visible()
                    raise ValueError("interrupted_after_link")

                def revoke(conn, *args, **kwargs):
                    result = original(conn, *args, **kwargs)
                    h.server.operator_credential_registry.revoke(credential)
                    return result

                def empty(conn):
                    for table in ("v2_threads", "v2_thread_events", "v2_assistant_composite_routes",
                                  "v2_send_receipts", "v2_thread_tags", "v2_assistant_composite_publications"):
                        assert not conn.execute(f"SELECT 1 FROM {table}").fetchone(), table
                    assert not conn.execute("SELECT 1 FROM session_event_tail WHERE stream_id LIKE 'thread:%'").fetchone()

                for target, method, inject, error in (
                        (ledger, "_authorize", denied_open, "thread_ledger_unauthorized"),
                        (thread_registry, "request", fail_open, "interrupted_after_open"),
                        (thread_record.Destination, "link", fail_link, "interrupted_after_link"),
                        (thread_registry, "request", revoke, "thread_public_append_unauthorized")):
                    with monkeypatch.context() as patch:
                        patch.setattr(target, method, inject)
                        denied = await client.rpc(START, request_id=KEY, input=BODY)
                        assert denied.get("error_code") == error, denied
                    await h.store.read_feature(empty)
                assert not h.tmux.inputs
            ledger, _ = await restart(h, ledger)
            await h.store.read_feature(empty)

    _run(tmp_path, journey, front_desk=True)


def test_competing_clients_and_changed_intent(tmp_path, monkeypatch):
    from test_thread_answer import ANSWER, answer, bind, seat
    from test_thread_record import rpc
    from test_thread_work_notice import notices
    from thread_reply_duty import return_due

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        await enable(h)
        async with clients(h, tmp_path) as ((_, sender), (_, reader)):
            async with operator(h, sender) as a, operator(h, sender) as b, operator(h, reader) as peer:
                async def start(socket, text=BODY):
                    return await socket.rpc(START, request_id=KEY, input=text)

                first, duplicate = await asyncio.gather(start(a), start(b))
                assert first == duplicate and first.get("state") == "saved", first
                identity = first["thread_id"]
                changed, wrong_actor = await asyncio.gather(start(b, BODY + "!"), start(peer))
                assert changed["error_code"] == "thread_public_append_request_conflict"
                assert wrong_actor["error_code"] == "thread_public_append_unauthorized"
                assert all("thread_id" not in msg and "dispatch_id" not in msg for msg in (changed, wrong_actor))
                for extra in (dict(thread_id=identity), dict(audience="private"), dict(retry_of="other"),
                              dict(expected_lead=None), dict(title="Changed")):
                    assert "error_code" in await a.rpc(START, request_id=KEY, input=BODY, **extra)
                assert "error_code" in await a.rpc(STATUS, original_request_id=KEY, request_id=KEY)
                assert "error_code" in await a.rpc(STATUS, original_request_id=KEY, thread_id=identity)
                assert "error_code" in await a.rpc("thread_ledger.thread.open", request_id=KEY, title="Ordinary")
                assert "error_code" in await a.rpc("thread_ledger.thread.append.v2", thread_id=identity,
                                                   request_id=KEY, input=BODY)
                assert "error_code" in await a.rpc("thread_ledger.thread.append.v1", thread_id=identity,
                                                   request_id=KEY, input=BODY, expected_lead=None)
                assert await h.receipts() == (1, 1)
                h.composite.thread_ledger = h.ledger
                await return_due(h.composite)
                alert, = await notices(h)
                assert f"thread show {identity} " in alert["body"]
                sequence = await bind(h, identity)
                await return_due(h.composite)
                _, notice = await notices(h)
                assert f"thread read {identity} {KEY} --assignment-sequence {sequence} " in notice["body"]
                await rpc(h, ANSWER, seat(h), request_id="answer", **answer(first, sequence))
                await return_due(h.composite)
                assert len(await notices(h)) == 2
                assert (await peer.rpc(STATUS, original_request_id=KEY))["state"] == "answered"
                assert await start(a) == dict(first, state="answered")
                other = await peer.rpc("thread_ledger.thread.append.v2", request_id="other",
                                       thread_id=identity, input="New")
                assert other["state"] == "saved"
                assert (await a.rpc(STATUS, original_request_id="other"))["state"] == "unknown"
                assert "error_code" in await peer.rpc(START, request_id="other", input="New")
                assert len((await a.rpc("thread_ledger.thread.list"))["threads"]) == 1
                contenders = await asyncio.gather(
                    a.rpc(START, request_id="race", input="A"), peer.rpc(START, request_id="race", input="B"))
                winner, = [item for item in contenders if "thread_id" in item]
                refused, = [item for item in contenders if "error_code" in item]
                assert "dispatch_id" not in refused
                for device in (a, peer):
                    result = await device.rpc(STATUS, original_request_id="race")
                    assert result["thread_id"] == winner["thread_id"]
                    assert result["dispatch_id"] == winner["dispatch_id"]
                assert len((await a.rpc("thread_ledger.thread.list"))["threads"]) == 2
                assert await h.receipts() == (3, 3)
                assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)


def test_current_audience_and_origin_proof(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from test_thread_direct import OPERATOR
    from test_thread_record import rpc
    from sessions import VerbError

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h)
        for action, fields in ((START, dict(input=BODY)), (STATUS, dict(original_request_id=KEY))):
            with pytest.raises(VerbError, match="unauthorized"):
                await rpc(h, action.removeprefix("thread_ledger."), OPERATOR, request_id="no-proof", **fields)
        async with clients(h, tmp_path) as ((credential, sender), (_, other)):
            registry = h.server.operator_credential_registry
            scoped = registry.issue("pentacle", scope={"stream": ledger.composite_stream})[1]
            async with operator(h, sender) as writer, operator(h, other) as reader:
                first = await writer.rpc(START, request_id=KEY, input=BODY)
                thread = first["thread_id"]

                async def hidden():
                    reply = await reader.rpc(STATUS, request_id="lookup", original_request_id=KEY)
                    assert reply == dict(type=STATUS + ".ok", request_id="lookup",
                                         original_request_id=KEY, state="unknown"), reply
                    denial = await writer.rpc(START, request_id=KEY, input=BODY)
                    assert "error_code" in denial and "thread_id" not in denial, denial
                    assert "pending" not in await reader.rpc(PENDING, thread_id=thread)

                async with operator(h, scoped) as limited:
                    for action, fields in ((START, dict(input=BODY)), (STATUS, dict(original_request_id=KEY))):
                        result = await limited.rpc(action, request_id="scope", **fields)
                        assert "error_code" in result and "thread_id" not in result
                ledger.public_append_standing_checker = lambda *_: True
                await hidden()
                ledger.public_append_standing_checker = None
                with monkeypatch.context() as patch:
                    patch.setattr(ledger, "_composite", SimpleNamespace(enabled=True,
                                                                       config=SimpleNamespace(stream_id="else:home")))
                    await hidden()

                def damage(conn, kind):
                    with conn:
                        if kind == "private":
                            conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                                         (thread, "different", "operator:other", "digest", "{}"))
                        elif kind == "mismatch":
                            conn.execute("DELETE FROM v2_thread_direct_starts WHERE thread_id=?", (thread,))
                            conn.execute("UPDATE v2_send_receipts SET display_text='unrelated' WHERE request_id=?", (KEY,))
                        else:
                            conn.execute("DELETE FROM v2_send_receipts WHERE request_id=?", (KEY,))

                for kind in ("private", "mismatch", "missing"):
                    await ledger.write(lambda conn: damage(conn, kind))
                    await hidden()
                registry.revoke(credential)
                for key in (KEY, "absent"):
                    for action, fields in ((START, dict(input="Changed", request_id=key)),
                                           (STATUS, dict(original_request_id=key, request_id="lookup"))):
                        result = await writer.rpc(action, **fields)
                        assert "unauthorized" in result["error_code"] and "thread_id" not in result
                assert len((await reader.rpc("thread_ledger.thread.list"))["threads"]) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("new_thread", [True, False])
def test_connection_loses_trust_before_insert(tmp_path, monkeypatch, new_thread):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        await enable(h)
        async with clients(h, tmp_path) as ((_, sender), _):
            async with operator(h, sender) as client:
                args = dict(type=START, request_id=KEY, input=BODY)
                if not new_thread:
                    args.update(type="thread_ledger.thread.append.v2", thread_id=await opened(h))
                original = h.store.admit_assistant_composite_input
                paused, resume = asyncio.Event(), asyncio.Event()

                async def pause(**kwargs):
                    paused.set()
                    await resume.wait()
                    return await original(**kwargs)

                monkeypatch.setattr(h.store, "admit_assistant_composite_input", pause)
                await client.send(args)
                try:
                    await asyncio.wait_for(paused.wait(), 3)
                    refused = await client.rpc("hello", client="pentacle", auth_v2={})
                    assert refused.get("error_code") == "operator_auth_invalid"
                finally:
                    resume.set()
                reply = await client.recv()
                assert reply["request_id"] == KEY and "error_code" in reply and "thread_id" not in reply
                assert await h.receipts() == (0, 0)
                assert await h.store.read_feature(
                    lambda c: c.execute("SELECT count(*) FROM v2_threads").fetchone()[0]) == int(not new_thread)

    _run(tmp_path, journey, front_desk=True)


def test_linked_start_recovers_without_moving_work_or_exposing_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "linked.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h)
        async with clients(h, tmp_path) as ((_, sender), (_, phone)):
            async with operator(h, sender) as writer:
                original = await writer.rpc(START, request_id="source", input="Earlier work")
                source = original["thread_id"]
                pending = await writer.rpc(PENDING, thread_id=source)
                args = dict(request_id=KEY, input="Independent question", linked_from=source)
                saved = await writer.rpc(START, **args)
                assert saved.get("state") == "saved", saved
                target = saved["thread_id"]
                assert target != source
                assert await writer.rpc(START, **args) == saved
                for invalid in ("", None, 3, "random"):
                    denied = await writer.rpc(START, request_id="bad", input="Invalid", linked_from=invalid)
                    assert denied.get("error_code") == "thread_id_invalid" and "thread_id" not in denied
                changed = await writer.rpc(START, request_id=KEY, input=args["input"])
                assert changed.get("error_code") == "thread_public_append_request_conflict"
                assert (await writer.rpc(PENDING, thread_id=source))["pending"] == pending["pending"]
            # The socket registry retains its original handlers across a store restart.
            socket_ledger = ledger
            ledger, _ = await restart(h, ledger)
            async with operator(h, phone) as reader:
                lookup = await reader.rpc(STATUS, request_id="recover", original_request_id=KEY)
                assert lookup["thread_id"] == target and lookup["state"] == "saved"
                show = dict(thread_id=target, include_context=True, append_protocol="composite_v2")
                detail = await reader.rpc("thread_ledger.thread.show", **show)
                assert detail.get("linked_from") == source, detail
                for current in (ledger, socket_ledger):
                    current.public_append_standing_checker = lambda conn, key: key == source
                hidden = await reader.rpc("thread_ledger.thread.show", **show)
                assert "linked_from" not in hidden and hidden["thread_id"] == target
                assert (await reader.rpc(PENDING, thread_id=target))["pending"][0]["request_id"] == KEY
                refused = await reader.rpc(START, request_id="denied", linked_from=source, input="No copy")
                assert "error_code" in refused and "thread_id" not in refused
                assert len((await reader.rpc("thread_ledger.thread.list"))["threads"]) == 2
            async with operator(h, sender) as writer:
                replay = await writer.rpc(START, **args)
                assert "error_code" in replay and "thread_id" not in replay
                recovered = await writer.rpc(STATUS, request_id="after-denial", original_request_id=KEY)
                assert recovered["thread_id"] == target and "linked_from" not in recovered

    _run(tmp_path, journey, front_desk=True)
