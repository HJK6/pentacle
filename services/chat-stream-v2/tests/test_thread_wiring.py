"""The ledger uses the feature reader, one writer entry, and the seat lock boundary."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import hashlib
import json
import logging
import sqlite3
import threading
import time

import pytest
from websockets.asyncio.client import connect

from _shared import operator_auth
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from main import assemble_server
from notification_answer_fixture import fixture
from store import FeatureReadTimeout, STREAM_TOKEN_HASH_VERSION, Store
import store_call_diag
import thread_filing
import thread_ledger
import thread_tags as tags
from test_thread_brief import OPERATOR
from test_thread_filing import LANDING, add_event, initialize_start, insert_lane_event, insert_receipt
from test_thread_publish_tags import prepare_ledger, run
from test_error_alerts import subject  # noqa: F401  (shared fixture)

SEAT = "fixture-host:v2-test"
COMPOSITE = "fixture-host:assistant"
TOKEN = "fixture-ledger-seat-token"


def _ledger_ops(diag):
    return {name: calls for name, (calls, _, _) in diag.ops.items()
            if name.startswith("ThreadLedger")}


def test_periodic_idle_source_questions_and_worker_diagnostics(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")

    async def body(h):
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        store = h.store
        writer, feature, slow = store.call_diag, store.feature_read_diag, store.slow_read_diag
        initial = _ledger_ops(writer)
        assert await filing.tick() == (dict.fromkeys(thread_filing.SOURCES, 0) | {"answers": 0, "replies": 0, "public_receipts": 0})
        assert _ledger_ops(writer) == initial
        assert _ledger_ops(feature)["ThreadLedgerFiling._ask_source.locals.question"] == len(thread_filing.SOURCES) - 1
        assert _ledger_ops(feature)["ThreadLedgerFiling._ask_answers.locals.question"] == 1
        assert _ledger_ops(slow)["ThreadLedgerFiling._ask_source.locals.question"] == 1
        assert _ledger_ops(slow)["ThreadLedgerFiling._ask_replies.locals.question"] == 1

        def seed(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source='started'")
        await store.submit(seed)
        await filing.tick()
        writer_page = "ThreadLedgerFiling._ask_source.locals.write"
        after_marker = initial | {writer_page: 1}
        assert _ledger_ops(writer) == after_marker
        assert await store.submit(lambda c: c.execute(
            "SELECT happened_at FROM v2_thread_filing_state WHERE source='started'").fetchone()[0])

        def one_event(conn):
            with conn:
                insert_lane_event(conn, "ledger-event", happened=tags.timestamp())
        await store.submit(one_event)
        assert (await filing.tick())["lane_events"] == 1
        assert _ledger_ops(writer) == after_marker | {writer_page: 2}
        await h.ledger.request("tag.add", {"subject": "spec_completion:ledger-event", "tag": "goal:epic_example"},
                               OPERATOR)
        await h.ledger.request("timeline", {"goal": "epic_example"}, OPERATOR)
        await h.ledger.request("tags", {"subject": "spec_completion:ledger-event"}, OPERATOR)
        assert _ledger_ops(writer)["ThreadLedger.request.locals.mutate"] == 1
        assert _ledger_ops(feature).get("ThreadLedger.request.locals.operation.timeline") == 1, "missing timeline label"
        assert _ledger_ops(slow).get("ThreadLedger.request.locals.operation.tags") == 1, "missing tags label"

        def counts():
            return {item["worker"]: item["feature_groups"]["thread_ledger"]["calls"]
                    for message in caplog.messages if (prefix := message.partition(" ")[0])
                    in {"store_call_top", "store_read_top"} and (item := json.loads(message[len(prefix) + 1:]))}

        expected = {diag.worker: sum(_ledger_ops(diag).values()) for diag in (writer, feature, slow)}
        original = store_call_diag.FEATURE_GROUPS
        with monkeypatch.context() as patch:
            misspelled = tuple((group, ("ThreadLedgr",) if group == "thread_ledger" else names)
                              for group, names in original)
            patch.setattr(store_call_diag, "FEATURE_GROUPS", misspelled)
            assert dict(store_call_diag.FEATURE_GROUPS)["thread_ledger"] == ("ThreadLedgr",)
            # Summaries reset their windows, so use a detached diagnostic copy for the negative control.
            clone = store_call_diag.StoreCallDiag(worker=writer.worker, window_origin=time.monotonic())
            clone._window_start = time.monotonic()
            clone._totals = dict(writer._totals)
            clone._summarize(time.monotonic())
            assert counts()[writer.worker] == 0 and expected[writer.worker] > 0
        for diag in (writer, feature, slow):
            diag._summarize(time.monotonic())
        assert counts() == expected

    run(tmp_path, body)


@pytest.mark.asyncio
async def test_ledger_read_labels_distinguish_list_views_and_merge_preview(tmp_path, monkeypatch):
    from test_thread_registry import command
    from test_thread_review import reviewed
    from test_thread_rolling import enable, live, show

    async with live(tmp_path, preview=False, active=False) as h:
        target = (await command(h, "open", caller=h.desk, title="Trail maps"))["thread_id"]
        await reviewed(h, h.desk, identity=target)
        plan = await command(h, "due", caller=h.desk, preview=True)
        original = h.store.read_feature
        calls = []

        async def trace(fn, **kwargs):
            name = store_call_diag.call_name(fn)
            if fn.__name__ in {"operation", "read_previews", "confirm_previews"}:
                calls.append((fn.__name__, name, kwargs.get("slow", False)))
            return await original(fn, **kwargs)

        monkeypatch.setattr(h.store, "read_feature", trace)
        for enabled in (False, True):
            if enabled:
                await enable(h, plan)
            calls.clear()
            await show(h)
            await command(h, "list")
            await command(h, "list", overview=True, include_context=True)
            await command(h, "list", overview=True, include_context=True, view="open_attention")
            await command(h, "merge.preview", h.thread, caller=h.desk, survivor_id=target)
            expected = [("thread.show", enabled), ("thread.list", False), ("thread.list.overview", enabled),
                        ("thread.list.open_attention", True), ("thread.merge.preview", True)]
            assert [(name, slow) for fn, name, slow in calls if fn == "operation"] == [
                ("ThreadLedger.request.locals.operation." + label, history)
                for label, history in expected
            ], "missing ledger action or incorrect reader"
            assert [name for fn, name, _ in calls if fn == "read_previews"] == [
                "ThreadLedger.request.locals.read_previews.thread.list.overview",
                "ThreadLedger.request.locals.read_previews.thread.list.open_attention",
            ]
            assert all(name.endswith((".thread.list.overview", ".thread.list.open_attention")) and slow
                       for fn, name, slow in calls if fn == "confirm_previews")


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_running_reply_probe_defers_one_writer_pass(tmp_path, monkeypatch, restart, late):
    async def body(h):
        now = datetime.fromisoformat("2026-01-02T01:00:00Z")

        def seed(conn):
            with conn:
                initialize_start(conn)
                for n in range(1, 5):
                    insert_receipt(conn, n)
        await h.store.submit(seed)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        await filing._ask_source("receipts")
        writer = "ThreadLedgerFiling._ask_replies.locals.write"
        read = h.store.read_feature
        decide = filing._replies_decision

        async def short_read(fn, *, slow):
            return await read(fn, slow=slow, deadline_s=0.25)

        async def delayed_probe(*, late=False):
            entered, release = threading.Event(), threading.Event()

            async def finished_before_handling(fn, *, slow):
                # The probe is still working at its deadline and done before the caller looks.
                try:
                    return await short_read(fn, slow=slow)
                except FeatureReadTimeout:
                    release.set()
                    await read(lambda conn: None, slow=True)
                    raise

            def delayed(*args, **kwargs):
                if kwargs.get("probe"):
                    entered.set()
                    assert release.wait(5)
                return decide(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(filing, "_replies_decision", delayed)
                patch.setattr(h.store, "read_feature", finished_before_handling if late else short_read)
                try:
                    count = await filing._ask_replies(now)
                    assert entered.is_set()
                    return count
                finally:
                    release.set()
                    await read(lambda conn: None, slow=True)

        monkeypatch.setattr(thread_filing, "PAGE_SIZE", 1)
        assert await filing._ask_replies(now) == 1
        start, end, rest = filing.reply_start, filing.reply_end, filing.reply_rest.copy()
        assert start[1] == "request-1" and end[1] == "request-4" and start in rest
        assert await delayed_probe(late=late) == 0
        assert writer not in _ledger_ops(h.store.call_diag)
        assert (filing.reply_start, filing.reply_end, filing.reply_rest) == (start, end, rest)

        expired = datetime.fromisoformat("2026-01-03T06:00:00Z")

        def waiting(conn):
            return [row[0] for row in conn.execute("""SELECT subject_id FROM v2_thread_filing_state
                WHERE reply_state='waiting' ORDER BY subject_id""")]

        requests = [f"request-{n}" for n in range(1, 5)]
        assert await h.store.submit(waiting) == requests
        if restart:
            assert h.store.stop()
            reopened = Store(str(tmp_path / "store.db"))
            reopened.start()
            try:
                ledger = thread_ledger.ThreadLedger(reopened, h.composite)
                await ledger.initialize()
                fresh = thread_filing.ThreadLedgerFiling(ledger)
                for n in range(4):
                    assert await fresh._ask_replies(expired) == 1
                    assert await reopened.submit(waiting) == requests[n + 1:]
            finally:
                reopened.stop()
                h.store.start()
            return

        assert await filing._ask_replies(now) == 1
        assert filing.reply_start[1] == "request-2"
        assert writer not in _ledger_ops(h.store.call_diag)
        # The next page gets one deferral, then the writer must decide it.
        now = expired
        assert await delayed_probe(late=late) == 0
        assert filing.reply_start[1] == "request-2"
        assert await delayed_probe(late=late) == 1
        assert _ledger_ops(h.store.call_diag)[writer] == 1
        assert await h.store.submit(waiting) == ["request-1", "request-2", "request-4"]
        assert await delayed_probe(late=late) == 0
        assert await filing._ask_replies(now) == 1
        assert await h.store.submit(waiting) == ["request-1", "request-2"]
        # A timeout before the callback starts must still take the writer immediately.
        async def queued(fn, *, slow):
            raise FeatureReadTimeout("queued")

        monkeypatch.setattr(h.store, "read_feature", queued)
        assert await filing._ask_replies(now) == 1
        assert await h.store.submit(waiting) == ["request-2"]
        assert await filing._ask_replies(now) == 1
        assert await h.store.submit(waiting) == []

    run(tmp_path, body)


def test_a_look_for_new_finals_reads_only_the_newest_events(tmp_path):
    async def body(h):
        schema = await h.store.submit(lambda conn: [row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_schema WHERE tbl_name='session_event_tail' AND type IN ('table','index') AND sql IS NOT NULL "
            "ORDER BY type DESC")])
        conn = sqlite3.connect(":memory:")
        conn.execute("ATTACH ':memory:' AS receipt_archive")
        for statement in schema:
            conn.execute(statement)
        conn.execute(schema[0].replace("session_event_tail", "receipt_archive.session_event_tail", 1))
        final = json.dumps(dict(kind="ASSIST_TEXT", raw=dict(stop_reason="end_turn")))
        for table, rows in (("main", {3: "old", 5: "a", 7: "a", 8: "b"}), ("receipt_archive", {2: "old", 6: "b", 9: "c"})):
            conn.executemany(f"""INSERT INTO {table}.session_event_tail
                (event_id,stream_id,session_created_at,identity,event_key,event_json,recorded_at) VALUES (?,?,1,?,?,?,1)""",
                             [(event, stream, str(event), str(event), final) for event, stream in rows.items()])
        asked = []
        conn.set_trace_callback(asked.append)
        assert thread_filing._finals_after(conn, 4, "receipt_archive.session_event_tail") == dict(a=7, b=8, c=9)
        conn.set_trace_callback(None)
        assert len(asked) == 2
        for statement in asked:
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statement)]
            assert plan[0].endswith("USING INTEGER PRIMARY KEY (rowid>?)"), plan
    run(tmp_path, body)


def test_reply_round_advances_without_writes_and_resets(monkeypatch, tmp_path):
    async def body(h):
        now = datetime.fromisoformat("2026-01-02T01:00:00Z")
        def seed(conn):
            with conn:
                initialize_start(conn)
                for number in range(1, 202):
                    insert_receipt(conn, number, request=f"request-{number:03}")
        await h.store.submit(seed)
        initial = thread_filing.ThreadLedgerFiling(h.ledger)
        await initial.tick(now=now)
        await initial.tick(now=now)
        def states(conn):
            return list(map(tuple, conn.execute(
                "SELECT * FROM v2_thread_filing_state WHERE source='reply' ORDER BY subject_stream,subject_id")))
        saved = await h.store.submit(states)
        assert len(saved) == 201
        visited = []
        decision = thread_filing._reply_decision
        def record(conn, row, instant, archive, ledger, windows):
            visited.append(row["subject_id"])
            return decision(conn, row, instant, archive, ledger, windows)
        monkeypatch.setattr(thread_filing, "_reply_decision", record)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        before_writer = _ledger_ops(h.store.call_diag)
        assert (await filing.tick(now=now))["replies"] == 200
        assert visited == [f"request-{n:03}" for n in range(1, 201)]
        assert _ledger_ops(h.store.call_diag) == before_writer
        assert await h.store.submit(states) == saved

        assert h.store.stop()
        reopened = Store(str(tmp_path / "store.db"))
        reopened.start()
        try:
            ledger = thread_ledger.ThreadLedger(reopened, h.composite)
            await ledger.initialize()
            restarted = thread_filing.ThreadLedgerFiling(ledger)
            visited.clear()
            assert (await restarted.tick(now=now))["replies"] == 200
            assert visited == [f"request-{n:03}" for n in range(1, 201)]
            assert await reopened.submit(states) == saved
        finally:
            reopened.stop()
            h.store.start()

        def proof(conn):
            with conn:
                anchor = add_event(conn, "USER", "2026-01-02T00:30:00Z")
                final = add_event(conn, "ASSIST_TEXT", "2026-01-02T00:50:00Z",
                                  transport="codex-rollout", phase="final_answer")
                insert_receipt(conn, 202, request="request-001", state="accepted", meta={"_input_proof": {
                    "proof_event_id": anchor, "proof_session_created_at": "session-birth"}})
                return final
        final = await h.store.submit(proof)
        visited.clear()
        assert (await filing.tick(now=now))["replies"] == 1
        assert visited == ["request-201"]
        visited.clear()
        waited = datetime.fromisoformat("2026-01-03T06:00:00Z")
        assert (await filing.tick(now=waited))["replies"] == 200
        assert visited[0] == "request-001"
        result = await h.ledger.request("tags", {"subject": "direct_reply:" + str(final)}, OPERATOR)
        assert result["episodes"][0]["target_kind"] == "none"

    run(tmp_path, body)


def test_unvalidated_archive_is_unknown_and_late_rebuild_timeout_keeps_entries(tmp_path, monkeypatch):
    async def body(h):
        from test_assistant_owed import ROOT, reply
        route = await h.route("input")
        await h.composite.publish(reply(h, route, tags=["none"], none_reason="No work lane applies"),
                                  actor_stream_id=ROOT)
        def seed(conn):
            with conn:
                initialize_start(conn)
                rowid = conn.execute("SELECT coalesce(max(rowid),0)+1 FROM v2_send_receipts").fetchone()[0]
                insert_receipt(conn, rowid, request="direct")
                pub_pos = conn.execute("SELECT max(rowid) FROM v2_assistant_composite_publications").fetchone()[0]
                conn.execute("INSERT INTO v2_thread_filing_state(source,position) VALUES ('publications',?)", (pub_pos,))
                conn.execute("INSERT INTO v2_thread_filing_state(source,position) VALUES ('routes',?)", (route["event_id"],))
        await h.store.submit(seed)
        exact = await h.ledger.request("timeline", {"stream": route["stream_id"]}, OPERATOR)
        binding = h.store._history_binding
        assert binding is not None
        with monkeypatch.context() as patch:
            patch.setattr(h.store, "_history_binding", None)
            with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
                await h.ledger.request("tags", {"subject": "operator_message:input"}, OPERATOR)
            with pytest.raises(ValueError, match="thread_rebuild_source_unavailable"):
                await h.ledger.request("rebuild", {}, OPERATOR)
            before = _ledger_ops(h.store.call_diag).get("ThreadLedgerFiling._ask_source.locals.write", 0)
            await thread_filing.ThreadLedgerFiling(h.ledger).tick()
            after = _ledger_ops(h.store.call_diag)["ThreadLedgerFiling._ask_source.locals.write"]
            assert after == before + 1  # The unknown receipt question runs the checked writer page.
        assert (await h.ledger.request("timeline", {"stream": route["stream_id"]}, OPERATOR))["entries"] == exact["entries"]

        native = h.store.read_feature
        count = 0
        async def fail_second_page(fn, **options):
            nonlocal count
            if fn.__name__ == "prepare":
                count += 1
                if count == 2:
                    raise FeatureReadTimeout("fixture second page")
            return await native(fn, **options)
        monkeypatch.setattr(h.store, "read_feature", fail_second_page)
        monkeypatch.setattr(thread_ledger, "REBUILD_PAGE_SIZE", 1)
        with pytest.raises(ValueError, match="thread_rebuild_source_unavailable"):
            await h.ledger.request("rebuild", {}, OPERATOR)
        assert count == 2
        assert (await h.ledger.request("timeline", {"stream": route["stream_id"]}, OPERATOR))["entries"] == exact["entries"]

    run(tmp_path, body)


@asynccontextmanager
async def _socket(url, *, seat=None, credential=None):
    async with connect(url) as websocket:
        welcome = json.loads(await websocket.recv())
        hello = {"type": "hello", "client": "fixture-ledger", "subscribe": {"mode": "rpc", "snapshot": False}}
        if seat:
            hello.update(from_stream_id=seat, stream_token=TOKEN)
        if credential:
            decoded = operator_auth.decode_envelope(credential)
            nonce = welcome["auth"]["operator"]["nonce"]
            proof = operator_auth.make_proof(decoded["proof_key"], nonce, decoded["credential_id"], decoded["client_kind"])
            hello.update(client=decoded["client_kind"], auth_v2={"scheme": operator_auth.AUTH_SCHEME,
                         "credential_id": decoded["credential_id"], "proof": proof})
        await websocket.send(json.dumps(hello))
        async with asyncio.timeout(5):
            while json.loads(await websocket.recv())["type"] != "ready":
                continue

        async def rpc(verb, key, **fields):
            await websocket.send(json.dumps({"type": verb, "request_id": key, **fields}))
            async with asyncio.timeout(10):
                while True:
                    reply = json.loads(await websocket.recv())
                    if reply.get("request_id") == key:
                        return reply
        yield rpc


async def _fixture_composite(server, store, generation):
    config = AssistantCompositeConfig(enabled=True, name="assistant", stream_id=COMPOSITE,
                                      direct_primary_stream_id=SEAT, direct_primary_generation=generation,
                                      strict_publication_default=False)
    async def dispatch(_route):
        return {"delivery": "landed"}
    composite = AssistantComposite(store, config=config, dispatch=dispatch)
    server.assistant_composite = composite
    composite.thread_ledger = server.thread_ledger
    await composite.ensure_projection()
    return composite


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuild_revocation", ["role", "actor"])
async def test_real_dispatch_leaves_reads_unlocked_and_fences_the_rebuild_swap(tmp_path, monkeypatch, rebuild_revocation):
    async with fixture(tmp_path, host="fixture-host") as (_, _, comms, provider, sessions, store):
        provider.stamp_send_echo = True
        await store.update_session("fixture-host", "v2-test", pane_pid="4242")
        await sessions.refresh()
        generation = sessions.get(SEAT)["session_generation"]
        await store.grant_stream_token("fixture-host", "v2-test", hashlib.sha256(TOKEN.encode()).hexdigest(),
                                       STREAM_TOKEN_HASH_VERSION)
        server = assemble_server(host="127.0.0.1", port=0, store=store, sessions=sessions, comms=comms,
                                 local_host="fixture-host")
        await server.thread_ledger.initialize()
        composite = await _fixture_composite(server, store, generation)
        await sessions.refresh()
        ledger = server.thread_ledger
        lock = server.host_transfer.actor_lock((SEAT, generation))
        def seed(conn):
            with conn:
                insert_lane_event(conn, "sample")
        await store.submit(seed)
        await ledger.request("tag.add", {"subject": "spec_completion:sample", "tag": "goal:epic_example"}, OPERATOR)
        def entry_snapshot(conn):
            return [tuple(row) for row in conn.execute("SELECT * FROM v2_thread_entries ORDER BY 1,2,3")]
        before = await store.submit(entry_snapshot)
        port = await server.bind()
        url = f"ws://127.0.0.1:{port}"
        native_timeline, native_rebuild = thread_ledger.timeline_rows, thread_ledger._rebuild_rows
        native_tag = tags.apply_tag

        def guarded_tag(*args, **kwargs):
            assert lock.locked()
            return native_tag(*args, **kwargs)

        async def close_actor():
            await store.update_session("fixture-host", "v2-test", status="closed")

        def unbind(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_direct_binding
                    (name,stream_id,generation,revision,updated_at) VALUES ('assistant',?,?,1,?)""",
                    ("fixture-host:replacement", "replacement", tags.timestamp()))

        try:
            async with _socket(url, seat=SEAT) as read_client, _socket(url, seat=SEAT) as send_client:
                for action, function, native in (("timeline", "timeline_rows", native_timeline),
                                                  ("rebuild", "_rebuild_rows", native_rebuild)):
                    parked, release = threading.Event(), threading.Event()
                    def hold(*args, **kwargs):
                        assert not lock.locked()
                        parked.set()
                        assert release.wait(4)
                        return native(*args, **kwargs)
                    with monkeypatch.context() as patch:
                        patch.setattr(thread_ledger, function, hold)
                        request = asyncio.create_task(read_client("thread_ledger." + action, f"read-{action}",
                            **({"goal": "epic_example"} if action == "timeline" else {})))
                        try:
                            assert await asyncio.to_thread(parked.wait, 3)
                            send = await asyncio.wait_for(send_client("send", f"send-{action}", stream_id=SEAT,
                                                                       text=f"Synthetic send during {action}"), 3)
                            assert send["type"] == "send.result", send
                            if action == "rebuild":
                                if rebuild_revocation == "actor":
                                    await close_actor()
                                else:
                                    await store.submit(unbind)
                        finally:
                            release.set()
                            result = await request
                    if action == "timeline":
                        assert result["type"] == "thread_ledger.timeline.ok"
                        with monkeypatch.context() as patch:
                            patch.setattr(tags, "apply_tag", guarded_tag)
                            assert (await send_client("thread_ledger.tag.add", "locked-correction",
                                subject="spec_completion:sample", tag="goal:epic_example"))["type"] == "thread_ledger.tag.add.ok"
                    else:
                        expected = {"actor": "actor_generation_changed", "role": "thread_ledger_unauthorized"}
                        assert result.get("error_code") == expected[rebuild_revocation], result
                        assert await store.submit(entry_snapshot) == before
                if rebuild_revocation == "actor":
                    return  # The rebuild assertion closed this seat.
                parked, release = threading.Event(), threading.Event()
                def final_hold(*parts, **kw):
                    parked.set()
                    assert release.wait(4)
                    return native_timeline(*parts, **kw)
                monkeypatch.setattr(thread_ledger, "timeline_rows", final_hold)
                request = asyncio.create_task(read_client("thread_ledger.timeline", "closed-read", stream=SEAT))
                try:
                    assert await asyncio.to_thread(parked.wait, 3)
                    await close_actor()
                finally:
                    release.set()
                result = await request
                assert result["type"] == "thread_ledger.timeline.error" and "entries" not in result
                assert result.get("error_code") in {"authentication_required", "actor_generation_changed"}
        finally:
            await composite.stop()
            await server.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_listener_serves_while_first_ledger_job_runs(tmp_path, monkeypatch, fail):
    path = tmp_path / "startup.db"
    prior = Store(str(path))
    prior.start()
    try:
        await prior.put(tags.REQUIRED, "on")
    finally:
        prior.stop()

    store = Store(str(path))
    server = assemble_server(host="127.0.0.1", port=0, store=store, local_host="fixture-host")
    registry = operator_auth.OperatorCredentialRegistry(tmp_path / "operator.json")
    server.operator_credential_registry = registry
    credential = registry.issue("pentacle")[1]
    listener = await server.bind()
    assert store._thread is None
    entered, release = threading.Event(), threading.Event()
    native = tags.initialize
    def startup(conn):
        entered.set()
        assert release.wait(5)
        if fail:
            raise RuntimeError("fixture ledger startup failed")
        native(conn)
    monkeypatch.setattr(tags, "initialize", startup)
    store.start()
    boot = asyncio.create_task(server.thread_ledger.initialize())
    url = f"ws://127.0.0.1:{listener}"
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        async with _socket(url, credential=credential) as read_client, _socket(url) as ping_client:
            read = asyncio.create_task(read_client("thread_ledger.setting.get", "boot-setting", name=tags.REQUIRED))
            try:
                pong = await asyncio.wait_for(ping_client("ping", "boot-ping"), 2)
                assert pong["type"] == "pong"
                assert not read.done()
            finally:
                release.set()
            await boot
            result = await read
            if fail:
                assert result["error_code"] == "thread_ledger_unavailable"
                assert await thread_filing.ThreadLedgerFiling(server.thread_ledger).tick() == {}
                assert store.no_reply_final_suffix == ""
            else:
                assert result["value"] == "on"
                assert store.no_reply_final_suffix == await store.read_feature(tags.tag_argument)
                bound = await store.open_session("fixture-host", "v2-test", provider="codex", pane_pid="1111")
                composite = await _fixture_composite(server, store, bound["session_generation"])
                try:
                    msg = {"composite_stream_id": COMPOSITE, "request_id": "first-publish",
                           "publish_kind": "prose", "message": "First note",
                           "_auth_context": {"token_verified": True, "stream_id": SEAT,
                                             "session_generation": bound["session_generation"]}}
                    with pytest.raises(ValueError, match="assistant_publish_tags_required"):
                        await composite.publish(msg, actor_stream_id=SEAT)
                    assert (await composite.publish(msg | {"tags": ["none"], "none_reason": "No work target in fixture"}, actor_stream_id=SEAT))["tags"] == ["none"]
                finally:
                    await composite.stop()
    finally:
        release.set()
        await boot
        await server.close()
        store.stop()


@pytest.mark.asyncio
async def test_assembly_registers_every_verb_without_store():
    server = assemble_server(host="127.0.0.1", port=0, local_host="fixture-host")
    assert set(server.thread_ledger.wire_handlers()) <= server.handlers.keys()
    assert thread_ledger.LOCK_FREE_READS <= server.lock_free_reads
    for action in thread_ledger.ACTIONS:
        verb = "thread_ledger." + action
        frames = await server._dispatch(json.dumps({"type": verb, "request_id": action}))
        assert frames[0]["type"] == verb + ".error" and frames[0]["error_code"] == "internal_error"


async def _ledger_boot(s, monkeypatch, *, fail):
    from alerts import Alerts

    alerts = Alerts()
    alerts.sink = s.service
    ledger = thread_ledger.ThreadLedger(s.store, s.server.assistant_composite)
    if fail:
        def broken(conn):
            raise RuntimeError("fixture ledger startup failed")
        with monkeypatch.context() as patch:
            patch.setattr(tags, "initialize", broken)
            await ledger.initialize()
    else:
        await ledger.initialize()
    return ledger, alerts


async def _ledger_facts(s):
    return [row["error_context"] for row in await s.notify._db.call("error_rows")
            if row["error_context"]["family"] == "daemon_feature"]


@pytest.mark.asyncio
async def test_ledger_initialize_failure_emits_one_fact_after_sink_setup(subject, monkeypatch):
    s = subject
    ledger, alerts = await _ledger_boot(s, monkeypatch, fail=True)
    assert ledger.available is False and ledger.init_error.startswith("RuntimeError")
    assert await _ledger_facts(s) == []  # nothing before the sink is announced
    await ledger.announce_initialize(alerts, boot_id="fixture:1:first")
    [fact] = await _ledger_facts(s)
    assert (fact["code"], fact["condition"], fact["episode_id"]) == (
        "thread_ledger_initialize_failed", "active", "thread_ledger_init:fixture:1:first")
    assert await s.store.get(thread_ledger.INIT_EPISODE_KEY) == fact["episode_id"]
    origin = await s.store.fetch_session("fixture", "v2-test")
    assert await s.store.append_session_event(
        "fixture:v2-test", {"kind": "USER", "text": "still chatting", "ts": "2026-12-13T05:00:00Z"},
        identity="ledger-down-append", limit=100) is not None
    assert origin is not None


@pytest.mark.asyncio
async def test_next_successful_boot_emits_recovered_with_original_episode(subject, monkeypatch):
    s = subject
    failed, alerts = await _ledger_boot(s, monkeypatch, fail=True)
    await failed.announce_initialize(alerts, boot_id="fixture:1:first")
    ledger, alerts = await _ledger_boot(s, monkeypatch, fail=False)
    assert ledger.available is True
    await ledger.announce_initialize(alerts, boot_id="fixture:2:second")
    [fact] = await _ledger_facts(s)
    assert (fact["condition"], fact["episode_id"]) == ("recovered", "thread_ledger_init:fixture:1:first")
    assert await s.store.get(thread_ledger.INIT_EPISODE_KEY) is None
    await ledger.announce_initialize(alerts, boot_id="fixture:3:third")
    assert len(await _ledger_facts(s)) == 1


@pytest.mark.asyncio
async def test_clean_boot_emits_nothing(subject, monkeypatch):
    s = subject
    ledger, alerts = await _ledger_boot(s, monkeypatch, fail=False)
    await ledger.announce_initialize(alerts, boot_id="fixture:1:clean")
    assert await _ledger_facts(s) == []
    assert await s.store.get(thread_ledger.INIT_EPISODE_KEY) is None


@pytest.mark.asyncio
async def test_consecutive_failed_boots_keep_one_episode_until_recovery(subject, monkeypatch):
    s = subject
    for boot in ("fixture:1:a", "fixture:2:b"):
        failed, alerts = await _ledger_boot(s, monkeypatch, fail=True)
        await failed.announce_initialize(alerts, boot_id=boot)
    [fact] = await _ledger_facts(s)
    assert (fact["condition"], fact["episode_id"]) == ("active", "thread_ledger_init:fixture:1:a")
    assert await s.store.get(thread_ledger.INIT_EPISODE_KEY) == "thread_ledger_init:fixture:1:a"
    ledger, alerts = await _ledger_boot(s, monkeypatch, fail=False)
    await ledger.announce_initialize(alerts, boot_id="fixture:3:c")
    facts = await _ledger_facts(s)
    assert [(f["condition"], f["episode_id"]) for f in facts] == [("recovered", "thread_ledger_init:fixture:1:a")]
    assert not [f for f in facts if f["condition"] == "active"]
    assert await s.store.get(thread_ledger.INIT_EPISODE_KEY) is None
