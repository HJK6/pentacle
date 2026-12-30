"""Durable operator requests through the registered ledger RPCs."""

import asyncio

import pytest

import test_send_semantics
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_direct import OPERATOR, prepare
from test_thread_overlap import restart

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
SETTING = "thread.append.v2.enabled"
APPEND = "thread.append.v2"
STATUS = "thread.append.status.v2"
PENDING = "thread.pending.v2"


async def rpc(h, action, auth=OPERATOR, **args):
    name = "thread_ledger." + action
    handler = h.ledger.wire_handlers()[name]
    return await handler({"type": name, "_auth_context": auth, **args})


async def opened(h, title="Notes"):
    desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
    try:
        return (await rpc(h, "thread.open", desk, title=title))["thread_id"]
    except VerbError as error:
        if error.code != "thread_open_lead_required":
            raise

    # With the hand-over on a desk's thread needs its lead. The service still opens one first.
    def bare(conn):
        import thread_public_append
        import thread_registry
        with conn:
            made = thread_registry.request(conn, h.ledger.composite_stream, "thread.open", {"title": title}, SEAT_A,
                                           h.gen[SEAT_A])["thread_id"]
            thread_public_append.record_public_open(conn, h.ledger.composite_stream, made, SEAT_A, h.gen[SEAT_A])
        return made
    return await h.store.submit(bare)


async def enable(h):
    await rpc(h, "setting.set", name=SETTING, value="on")


async def show(h, identity, **args):
    return await rpc(h, "thread.show", thread_id=identity, include_context=True, **args)


def test_agentless_admission(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "ledger.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h)
        args = dict(thread_id=identity, request_id="first", input="  Original\n" + "full text " * 64)
        lookup = dict(thread_id=identity, original_request_id="first", request_id="lookup")
        legacy = await show(h, identity)
        assert legacy["append_protocol"] == "composite_v1" and legacy["append_target"] is None
        assert "pending_protocol" not in legacy
        with pytest.raises(VerbError, match="thread_public_append_stale_lead"):
            await rpc(h, "thread.append.v1", **args, expected_lead={
                "stream_id": SEAT_B, "generation": h.gen[SEAT_B],
            })
        assert await rpc(h, STATUS, **lookup) == {
            "type": "thread_ledger.thread.append.status.v2.ok", **lookup, "state": "unknown",
        }
        assert (await show(h, identity))["append_protocol"] == "composite_v1"
        detail = await show(h, identity, append_protocol="composite_v2")
        assert detail["append_protocol"] == "composite_v2" and detail["append_target"] is None
        first, replay = await asyncio.gather(rpc(h, APPEND, **args), rpc(h, APPEND, **args))
        assert first["dispatch_id"]
        saved = {"state": "saved", "dispatch_id": first["dispatch_id"]}
        assert first == replay == {
            "type": "thread_ledger.thread.append.v2.ok", "thread_id": identity, "request_id": "first", **saved,
        }
        ledger, filing = await restart(h, ledger)
        await filing.tick()
        assert await rpc(h, STATUS, **lookup) == {
            "type": "thread_ledger.thread.append.status.v2.ok", **lookup, **saved,
        }
        assert await rpc(h, APPEND, **args) == first
        await rpc(h, "rebuild")
        page = await rpc(h, "timeline", thread=identity, full=True)
        entry, = [e for e in page["entries"] if e["subject_kind"] == "operator_message"]
        assert entry["request_id"] == "first" and entry["full_text"] and entry["text"] == args["input"]
        work = await rpc(h, PENDING, request_id="reopen", thread_id=identity)
        assert [row["dispatch_id"] for row in work["pending"]] == [first["dispatch_id"]]
        assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)


def test_immutable_request_and_current_access(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h)
        other = await opened(h, "Elsewhere")
        await enable(h)
        args = dict(thread_id=identity, request_id="immutable", input="Exact text")
        check = dict(thread_id=identity, original_request_id="immutable", request_id="lookup")
        saved = await rpc(h, APPEND, **args)
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, APPEND, **dict(args, input="Exact text "))
        with pytest.raises(VerbError, match="unauthorized|conflict"):
            await rpc(h, APPEND, **dict(args, thread_id=other))
        assert (await rpc(h, STATUS, **dict(check, thread_id=other)))["state"] == "unknown"
        with pytest.raises(VerbError, match="request_invalid"):
            await rpc(h, STATUS, **dict(check, request_id="immutable"))
        with pytest.raises(VerbError, match="request_invalid"):
            await rpc(h, APPEND, **args, expected_lead=None)
        stranger = dict(OPERATOR, operator_principal="operator:other")
        with pytest.raises(VerbError, match="unauthorized|conflict"):
            await rpc(h, APPEND, stranger, **args)
        for auth in ({}, dict(OPERATOR, scoped_principal="scoped"), dict(OPERATOR, service_authenticated=True)):
            with pytest.raises(VerbError, match="unauthorized"):
                await rpc(h, APPEND, auth, **args)
            with pytest.raises(VerbError, match="unauthorized"):
                await rpc(h, STATUS, auth, **check)
            with pytest.raises(VerbError, match="unauthorized"):
                await rpc(h, PENDING, auth, thread_id=identity, request_id="read")

        ledger.public_append_standing_checker = lambda conn, key: key == identity
        assert (await show(h, identity, append_protocol="composite_v2"))["append_protocol"] != "composite_v2"
        for action, fields in ((APPEND, args), (STATUS, check), (STATUS, dict(check, original_request_id="absent")),
                               (PENDING, dict(thread_id=identity, request_id="read")),
                               ("timeline", dict(thread=identity, full=True)),
                               ("tags", dict(subject="operator_message:immutable"))):
            with pytest.raises(VerbError, match="unauthorized"):
                await rpc(h, action, **fields)
        ledger.public_append_standing_checker = None
        from types import SimpleNamespace
        with monkeypatch.context() as patch:
            patch.setattr(ledger, "_composite", SimpleNamespace(enabled=True,
                                                               config=SimpleNamespace(stream_id="other:assistant")))
            for action, fields in ((APPEND, args), (STATUS, check),
                                   (PENDING, dict(thread_id=identity, request_id="read")),
                                   ("timeline", dict(thread=identity, full=True))):
                with pytest.raises(VerbError, match="unauthorized"):
                    await rpc(h, action, **fields)

        await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
        assert await rpc(h, APPEND, **args) == saved
        seat = {"token_verified": True, "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]}
        page = await rpc(h, "timeline", seat, thread=identity, full=True)
        assert [e["text"] for e in page["entries"] if e.get("request_id")] == [args["input"]]
        await rpc(h, "thread.lead.clear", thread_id=identity)
        with pytest.raises(VerbError, match="unauthorized"):
            await rpc(h, "timeline", seat, thread=identity, full=True)
        await rpc(h, "thread.finish", thread_id=other, request_id="finish", reason="Done",
                  evidence="receipt:1", expected_revision=(await show(h, other))["revision"])
        assert (await show(h, other, append_protocol="composite_v2"))["append_protocol"] != "composite_v2"
        with pytest.raises(VerbError, match="thread_transition_invalid"):
            await rpc(h, APPEND, **dict(args, thread_id=other, request_id="closed"))
        assert (await show(h, identity, append_protocol="composite_v2"))["pending_protocol"] == "composite_v2"
        assert await rpc(h, APPEND, **args) == saved
        assert (await rpc(h, STATUS, **check))["state"] == "saved"
        assert len((await rpc(h, PENDING, thread_id=identity, request_id="read"))["pending"]) == 1

    _run(tmp_path, journey, front_desk=True)


def test_pending_pages_are_independent_of_history_and_terminal_rows(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h)
        await enable(h)
        args = dict(thread_id=identity, input="One")
        order = ["z-old", "a-next", "middle", "answer", "drop", "latest"]
        saved = [await rpc(h, APPEND, **args, request_id=key) for key in order]

        def terminal_rows(conn):
            # Simulate durable settlement by the publication and explicit drop owners.
            with conn:
                conn.execute("""UPDATE v2_assistant_composite_routes SET answered_by_event_id=123
                    WHERE dispatch_id=?""", (saved[3]["dispatch_id"],))
                conn.execute("""UPDATE v2_assistant_composite_routes SET error_code='dropped'
                    WHERE dispatch_id=?""", (saved[4]["dispatch_id"],))

        await ledger.write(terminal_rows)
        for i, state in ((3, "answered"), (4, "dropped")):
            result = await rpc(h, STATUS, thread_id=identity, request_id="lookup-" + str(i),
                               original_request_id=order[i])
            assert result["state"] == state and result["dispatch_id"] == saved[i]["dispatch_id"]
            assert await rpc(h, APPEND, **args, request_id=order[i]) == dict(saved[i], state=state)
        recent = await rpc(h, "timeline", thread=identity, full=True, limit=2)
        assert "z-old" not in [e.get("request_id") for e in recent["entries"]]
        query = dict(thread_id=identity, request_id="page", limit=2)
        first = await rpc(h, PENDING, **query)
        assert first["thread_id"] == identity and first["request_id"] == "page"
        assert type(first["next_key"]) is int and 0 < first["next_key"] < 2**53
        rest = await rpc(h, PENDING, **dict(query, request_id="more", after_key=first["next_key"]))
        assert rest["next_key"] is None
        assert first["pending"] + rest["pending"] == [
            {k: v for k, v in saved[i].items() if k != "type"} for i in (0, 1, 2, 5)
        ]
        for bad in (dict(limit=True), dict(limit=101), dict(limit=0), dict(after_key=-1),
                    dict(after_key=True), dict(after_key=2**53)):
            with pytest.raises(VerbError, match="invalid"):
                await rpc(h, PENDING, **(query | bad))

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.retired_evolution_path
def test_legacy_routes_cannot_consume_a_saved_request(tmp_path, monkeypatch):
    from test_thread_direct import install_fake_launcher, start_args

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await prepare(h)
        identity = await opened(h)
        lead = (await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B))["lead"]
        await enable(h)
        legacy = await show(h, identity)
        assert legacy["append_protocol"] == "composite_v1" and legacy["append_target"] == lead
        assert (await show(h, identity, append_protocol="composite_v2"))["append_protocol"] == "composite_v2"
        args = dict(thread_id=identity, request_id="saved", input="Question")
        await rpc(h, APPEND, **args)
        for action in ("thread.append", "thread.append.v1"):
            with pytest.raises(VerbError, match="conflict"):
                await rpc(h, action, **args, expected_lead=lead)
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, "thread.append.v1", **dict(args, request_id="retry"), retry_of="saved", expected_lead=lead)
        status = dict(thread_id=identity, request_id="check", original_request_id="saved")
        assert (await rpc(h, "thread.append.status", **status))["state"] == "unknown"
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, "thread.direct.start", **start_args(request_id="saved"))
        assert not calls
        with pytest.raises((ValueError, VerbError), match="thread_public_append_request_conflict"):
            await h.server._on_send({"stream_id": SEAT_B, "request_id": args["request_id"],
                                     "text": args["input"], "_auth_context": OPERATOR})
        for _ in range(2):
            await filing.tick()
            assert await h.store.claim_assistant_composite_route(stream_id="thread:" + identity, owner="worker") is None
        assert not h.tmux.inputs
        activity = await h.store.assistant_composite_activity(stream_id="thread:" + identity)
        assert activity["saved"]["response_state"] == "awaiting_reply"
        assert (await rpc(h, STATUS, **status))["state"] == "saved"
        legacy_args = dict(args, request_id="v1")
        assert (await rpc(h, "thread.append.v1", **legacy_args, expected_lead=lead))["state"] == "admitted"
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, APPEND, **legacy_args)
        assert (await rpc(h, STATUS, **dict(status, original_request_id="v1")))["state"] == "unknown"

    _run(tmp_path, journey, front_desk=True)


def test_cross_client_recovery(tmp_path, monkeypatch):
    from _shared import operator_auth
    from test_thread_wiring import _socket

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        server = h.server
        server.host, server.binds, server.port = "127.0.0.1", ["127.0.0.1"], 0
        registry = server.operator_credential_registry = operator_auth.OperatorCredentialRegistry(tmp_path / "ops.json")
        desktop = registry.issue("pentacle")[1]
        mobile_id, mobile = registry.issue("pentacle-mobile")
        scoped = registry.issue("pentacle", scope={"stream": "other:assistant"})[1]
        url = "ws://127.0.0.1:" + str(await server.bind())
        try:
            async with _socket(url, credential=desktop) as web:
                detail = await web("thread_ledger.thread.show", "show", thread_id=identity, include_context=True,
                                   append_protocol="composite_v2")
                assert detail.get("append_protocol") == "composite_v2", detail
                args = dict(thread_id=identity, input="Full original\n" + "x" * 300)
                first = await web("thread_ledger." + APPEND, "web", **args)
                assert first.get("state") == "saved", first
            async with _socket(url, credential=mobile) as phone:
                status = await phone("thread_ledger." + STATUS, "lookup", thread_id=identity, original_request_id="web")
                assert status.get("state") == "saved" and status["dispatch_id"] == first["dispatch_id"], status
                pending = await phone("thread_ledger." + PENDING, "read", thread_id=identity)
                assert [item["request_id"] for item in pending["pending"]] == ["web"]
                page = await phone("thread_ledger.timeline", "history", thread=identity, full=True)
                assert [row["text"] for row in page["entries"] if row.get("request_id")] == [args["input"]]
                denied = await phone("thread_ledger." + APPEND, "web", **args)
                assert denied["error_code"] == "thread_public_append_unauthorized"
                second = await phone("thread_ledger." + APPEND, "phone", **dict(args, input="From phone"))
                assert second.get("state") == "saved", second
                registry.revoke(mobile_id)
                denied = await phone("thread_ledger." + APPEND, "phone", **dict(args, input="Changed"))
                assert denied["error_code"] == "thread_public_append_unauthorized", denied
                for action, fields in ((STATUS, dict(thread_id=identity, original_request_id="web")),
                                       (PENDING, dict(thread_id=identity)), ("timeline", dict(thread=identity)),
                                       (APPEND, args)):
                    denied = await phone("thread_ledger." + action, "revoked-" + action, **fields)
                    assert "unauthorized" in denied["error_code"], denied
            async with _socket(url, credential=desktop) as web:
                status = await web("thread_ledger." + STATUS, "lookup", thread_id=identity, original_request_id="phone")
                assert status["state"] == "saved" and status["dispatch_id"] == second["dispatch_id"]
                page = await web("thread_ledger." + PENDING, "read", thread_id=identity)
                assert [row["request_id"] for row in page["pending"]] == ["web", "phone"]
                assert await web("thread_ledger." + APPEND, "web", **args) == first
            # Scoped sockets receive a restricted snapshot instead of the operator ready frame.
            from test_advisor_rule_forward import operator
            async with operator(h, scoped) as client:
                denied = await client.rpc("thread_ledger." + PENDING, thread_id=identity)
                assert "error_code" in denied and "pending" not in denied
        finally:
            await server.close()

    _run(tmp_path, journey, front_desk=True)


def test_public_v1_history_audience(tmp_path, monkeypatch):
    from _shared import operator_auth
    from test_advisor_rule_forward import operator
    from test_thread_wiring import _socket

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        _ledger, filing = await prepare(h)
        identity = await opened(h)
        lead = (await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B))["lead"]
        server = h.server
        server.host, server.binds, server.port = "127.0.0.1", ["127.0.0.1"], 0
        registry = server.operator_credential_registry = operator_auth.OperatorCredentialRegistry(tmp_path / "ops.json")
        desktop, mobile = registry.issue("pentacle")[1], registry.issue("pentacle-mobile")[1]
        scoped = registry.issue("pentacle", scope={"stream": "other:assistant"})[1]
        url = "ws://127.0.0.1:" + str(await server.bind())
        try:
            async with _socket(url, credential=desktop) as web, _socket(url, credential=mobile) as phone:
                text = "V1 original " + "y" * 300
                first = await web("thread_ledger.thread.append.v1", "v1", thread_id=identity,
                                  input=text, expected_lead=lead)
                assert first.get("state") == "admitted", first
                page = await phone("thread_ledger.timeline", "read", thread=identity, full=True)
                row, = [row for row in page["entries"] if row["subject_kind"] == "operator_message"]
                assert row["request_id"] == "v1" and row["full_text"] and row["text"] == text
                lookup = await phone("thread_ledger.thread.append.status", "status", thread_id=identity,
                                     original_request_id="v1")
                assert lookup["error_code"] == "thread_public_append_unauthorized", lookup
                assert "delivery" not in row

                # Refused before input, the message is marked on every client of the operator.
                await rpc(h, "thread.lead.clear", thread_id=identity)
                await filing.tick()
                for client in (web, phone):
                    page = await client("thread_ledger.timeline", "refused", thread=identity, full=True)
                    row, = [row for row in page["entries"] if row["subject_kind"] == "operator_message"]
                    assert row["request_id"] == "v1" and row["delivery"] == "not_delivered"
            async with operator(h, scoped) as client:
                denied = await client.rpc("thread_ledger.timeline", thread=identity, full=True)
                assert not any("delivery" in row for row in denied.get("entries", []))
        finally:
            await server.close()

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.retired_evolution_path
def test_private_thread_is_never_a_public_source(tmp_path, monkeypatch):
    from test_thread_direct import install_fake_launcher, start_args

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        install_fake_launcher(h, monkeypatch, [])
        await enable(h)
        private = await rpc(h, "thread.direct.start", **start_args())
        identity = private["thread_id"]
        assert "pending_protocol" not in await show(h, identity, append_protocol="composite_v2")
        for action, fields in ((APPEND, dict(input="Public")), (STATUS, dict(original_request_id="absent")),
                               (PENDING, {})):
            with pytest.raises(VerbError, match="unauthorized"):
                await rpc(h, action, thread_id=identity, request_id="read", **fields)
        public = await opened(h)
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, APPEND, thread_id=public, request_id="start-one", input="Public")

    _run(tmp_path, journey, front_desk=True)


def test_failed_membership_rolls_back_user_receipt_and_work(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h)
        await enable(h)

        def abort(conn):
            with conn:
                conn.execute("""CREATE TRIGGER refuse_membership BEFORE INSERT ON v2_thread_tags
                    WHEN NEW.subject_kind='operator_message' BEGIN SELECT RAISE(ABORT,'rollback-test'); END""")

        await ledger.write(abort)
        args = dict(thread_id=identity, request_id="retry", input="Once")
        with pytest.raises(sqlite3.IntegrityError, match="rollback-test"):
            await rpc(h, APPEND, **args)
        check = await rpc(h, STATUS, thread_id=identity, request_id="lookup", original_request_id="retry")
        assert check["state"] == "unknown" and "dispatch_id" not in check
        assert await h.receipts("thread:" + identity) == (0, 0)
        assert not await h.store.read_feature(lambda c: c.execute(
            "SELECT 1 FROM session_event_tail WHERE stream_id=?", ("thread:" + identity,)).fetchone())
        await ledger.write(lambda c: c.execute("DROP TRIGGER refuse_membership"))
        assert (await rpc(h, APPEND, **args))["state"] == "saved"

    _run(tmp_path, journey, front_desk=True)


def test_membership_cannot_be_redirected_by_a_tag_edit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity, other = await opened(h), await opened(h, "Other")
        await enable(h)
        await rpc(h, APPEND, thread_id=identity, request_id="fixed", input="Only here")
        for action, target in (("tag.add", other), ("tag.remove", identity)):
            with pytest.raises(VerbError, match="conflict"):
                await rpc(h, action, subject="operator_message:fixed", tag="thread:" + target)
        page = await rpc(h, "timeline", thread=other, full=True)
        assert not any(e.get("request_id") for e in page["entries"])

    _run(tmp_path, journey, front_desk=True)


def test_pages_do_not_scan_unrelated_history(tmp_path, monkeypatch):
    """Count SQLite work, independent of machine speed and other test traffic."""
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h)
        await enable(h)
        await rpc(h, APPEND, thread_id=identity, request_id="here", input="Question")
        read = h.store.read_feature
        counts = []

        async def measured(fn, **kwargs):
            def observe(conn):
                steps = 0

                def count():
                    nonlocal steps
                    steps += 100

                conn.set_progress_handler(count, 100)
                try:
                    return fn(conn)
                finally:
                    conn.set_progress_handler(None, 0)
                    counts.append(steps)

            return await read(observe, **kwargs)

        async def pages():
            with monkeypatch.context() as patch:
                patch.setattr(h.store, "read_feature", measured)
                page = await rpc(h, PENDING, request_id="read", thread_id=identity, limit=1)
                assert [item["request_id"] for item in page["pending"]] == ["here"]
                history = await rpc(h, "timeline", thread=identity, limit=2, full=True)
                assert [e["text"] for e in history["entries"] if e.get("request_id")] == ["Question"]
            return counts[-2:]

        def unrelated(conn):
            with conn:
                conn.execute("""WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<2000)
                    INSERT INTO v2_thread_entries
                    SELECT 'operator_message','other:assistant',CAST(i AS TEXT),'operator_message',
                        '2099-01-01T00:00:00Z','operator','Other','','{}',0,'2099-01-01T00:00:00Z' FROM n""")
                conn.execute("""INSERT INTO v2_assistant_composite_routes
                    (route_id,stream_id,input_identity,input_request_id,payload_digest,body,
                     routing_state,created_at,updated_at,event_id)
                    SELECT 'other-'||subject_id,subject_stream,subject_id,subject_id,'digest','Other',
                        'resolved',happened_at,written_at,rowid FROM v2_thread_entries
                    WHERE subject_stream='other:assistant'""")

        before = await pages()
        await ledger.write(unrelated)
        after = await pages()
        print("pending and timeline VM steps before and after 2000 unrelated rows", before, after)
        assert all(new <= old * 2 + 500 for old, new in zip(before, after))

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind", ["photo", "voice", "opening"])
def test_media_bound_to_saved_thread_request(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h)
        await enable(h)
        image = dict(key=test_send_semantics.SHA, mime="image/png", bytes=len(test_send_semantics.PNG))
        action = "thread.start.v2" if kind == "opening" else APPEND
        request = dict(request_id="media-request", input="Original message")
        if kind != "opening":
            request["thread_id"] = identity
        media = dict(voice=dict(duration_s=4)) if kind == "voice" else dict(attachments=[image])
        args = dict(request, **media)
        from test_thread_start import clients, operator
        async with clients(h, tmp_path) as ((_, desktop), (_, phone)):
            async with operator(h, desktop) as web:
                command = "thread_ledger." + action
                saved = await web.rpc(command, **args)
                assert saved.get("state") == "saved", saved
                assert await web.rpc(command, **args) == saved
                assert (await web.rpc(command, **request))["type"].endswith(".error")
            thread = saved["thread_id"]
            async with operator(h, phone) as reader:
                history = await reader.rpc("thread_ledger.timeline", thread=thread, full=True)
                messages = [row for row in history["entries"] if row.get("request_id") == request["request_id"]]
                assert len(messages) == 1 and messages[0]["text"] == request["input"]
                for name, value in media.items():
                    assert messages[0][name] == value
                ledger.public_append_standing_checker = lambda conn, key: key == thread
                denied = await reader.rpc("thread_ledger.timeline", thread=thread, full=True)
                assert denied.get("error_code") == "thread_public_append_unauthorized", denied

    _run(tmp_path, journey, front_desk=True)


def test_media_follows_assignment_after_restart(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SENDER
    from test_thread_answer import READ, bind, reference, seat
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "media.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h)
        await enable(h)
        photos = [dict(key=test_send_semantics.SHA, mime="image/png")]
        saved = await rpc(h, APPEND, thread_id=identity, input="", request_id="photo", attachments=photos)
        seq = await bind(h, identity)
        read = await rpc(h, READ, seat(h), request_id="first", **reference(saved, seq))
        assert read["attachments"] == photos and read["input"] == ""
        await restart(h, ledger)
        replacement = await bind(h, identity, SENDER)
        with pytest.raises(VerbError):
            await rpc(h, READ, seat(h), request_id="stale", **reference(saved, seq))
        view = await rpc(h, READ, seat(h, SENDER), request_id="reassigned", **reference(saved, replacement))
        assert view["attachments"] == photos
        assert [r["attachments"] for r in view["entries"] if r.get("request_id") == "photo"] == [photos]
        preview = await rpc(h, "timeline", thread=identity, full=False)
        assert all("attachments" not in r for r in preview["entries"])

    _run(tmp_path, journey, front_desk=True)


def test_media_refusal_precedes_new_thread_and_closed_decision(tmp_path, monkeypatch):
    from test_thread_wake import decide
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        source = await opened(h)
        await decide(h, source, "finish", "close", evidence="Done")
        await enable(h)
        current = await show(h, source, append_protocol="composite_v2")
        assert "closed_protocol" not in current and "media_protocol" not in current
        decision = dict(route="new", expected_revision=current["revision"])
        request = dict(thread_id=source, input="Caption", request_id="closed", closed_decision=decision)
        photos = [dict(key=test_send_semantics.SHA, mime="image/png")]
        from test_thread_start import clients, operator, START
        append = "thread_ledger." + APPEND
        async with clients(h, tmp_path) as ((_, desktop), _), operator(h, desktop) as web:
            for bad in (dict(voice={"duration_s": True}), dict(voice={"duration_s": 0.0001}),
                        dict(attachments=photos, voice={"duration_s": 3}), dict(attachments=[]),
                        dict(attachments=[dict(key="not-a-blob", mime="image/jpeg")])):
                for name, args in ((append, request), (START, dict(input="First", request_id="first"))):
                    refused = await web.rpc(name, **args, **bad)
                    assert refused.get("error_code") in ("thread_media_invalid", "attachment_invalid"), refused
            saved = await web.rpc(append, **request, attachments=photos)
            assert saved.get("destination_thread_id") and saved["destination_thread_id"] != source, saved
            assert await web.rpc(append, **request, attachments=photos) == saved
            target = await web.rpc("thread_ledger.timeline", thread=saved["destination_thread_id"], full=True)
            assert [r["attachments"] for r in target["entries"] if r.get("request_id") == "closed"] == [photos]

    _run(tmp_path, journey, front_desk=True)
