"""Old public writers stop before new admission. Previously accepted work remains readable."""
import pytest

import test_send_semantics
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_direct import prepare, install_transcript
from test_thread_overlap import restart
from test_thread_public_filing import turn
from test_thread_record import APPEND, STATUS, enable, rpc, show

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
CUTOFF = "thread.legacy.cutoff"


async def cutoff(h, value="on"):
    await rpc(h, "setting.set", name=CUTOFF, value=value)


def test_old_writers_stop_together_while_reads_survive_and_v2_can_pause(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "cutoff.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h, "off")
        install_transcript(h, monkeypatch)
        args = await turn(h, SEAT_B, "before")
        thread = args["thread_id"]
        desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "setting.set", desk, name=CUTOFF, value="on")
        assert (await rpc(h, "thread.append.v1", **args))["state"] == "admitted"
        await cutoff(h)
        ledger, filing = await restart(h, ledger)
        assert (await show(h, thread))["append_target"] is None
        for verb in ("thread.append", "thread.append.v1"):
            with pytest.raises(VerbError, match="thread_writer_upgrade_required"):
                await rpc(h, verb, **dict(args, request_id="stale-" + verb))
        with pytest.raises(VerbError, match="thread_writer_upgrade_required"):
            await rpc(h, "thread.append.v1", **dict(args, request_id="replacement", retry_of="before"))
        lookup = dict(thread_id=thread, request_id="lookup", original_request_id="before")
        assert (await rpc(h, "thread.append.status", **lookup))["state"] == "admitted"
        await filing.tick()
        assert not h.tmux.inputs
        fresh = dict(thread_id=thread, request_id="after", input="Continue")
        with pytest.raises(VerbError, match="thread_append_v2_disabled"):
            await rpc(h, APPEND, **fresh)
        await enable(h)
        assert (await rpc(h, APPEND, **fresh))["state"] == "saved"
        await enable(h, "off")
        assert (await rpc(h, STATUS, **dict(lookup, original_request_id="after")))["state"] == "saved"
        with pytest.raises(VerbError, match="thread_writer_upgrade_required"):
            await rpc(h, "thread.append.v1", **dict(args, request_id="after-stop"))
        assert not h.tmux.inputs
    _run(tmp_path, journey, front_desk=True)


def test_cutoff_rejects_unbound_questions_and_reports(tmp_path, monkeypatch):
    from test_thread_assets import ask, publish, setup

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (thread, notify, assets):
            await cutoff(h)
            question, report = ask(h, thread), publish(h, thread)
            for send, message in ((notify.prompt, question), (assets.asset, report)):
                old = dict(message)
                del old["thread_id"]
                result = await send(old)
                assert result.get("error_code") == "thread_writer_upgrade_required", result
                assert (await send(message))["type"].endswith(".ok")
    _run(tmp_path, journey, front_desk=True)


def test_legacy_native_reservation_is_read_only_after_cutoff(tmp_path, monkeypatch):
    from test_thread_direct import OPERATOR
    import thread_public_append as native

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        args = await turn(h, SEAT_B, "reserved")

        def reserve(conn):
            with conn:
                return native.reserve(conn, ledger, args, OPERATOR)

        assert not (await ledger.write(reserve))["reconcile_only"]
        claim = dict(args["expected_lead"], thread_id=args["thread_id"], request_id=args["request_id"])
        assert await ledger.write(lambda conn: native.delivery_allowed(conn, ledger, claim))
        await cutoff(h)
        assert not await ledger.write(lambda conn: native.delivery_allowed(conn, ledger, claim))
        assert (await ledger.write(reserve))["reconcile_only"]
        await rpc(h, "thread.append", **args)
        assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)


def test_cutoff_keeps_existing_home_receipt_without_dispatching_again(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import COMPOSITE_CHAT
    from test_thread_direct import OPERATOR

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        frame = {"stream_id": COMPOSITE_CHAT, "text": "Existing home work", "optimistic_id": "home-one",
                 "request_id": "home-first", "_auth_context": OPERATOR}
        original = await h.server._on_send(frame)
        await cutoff(h)
        replay = await h.server._on_send(frame)
        assert replay["receipt_id"] == original["receipt_id"]
        with pytest.raises(VerbError, match="thread_writer_upgrade_required"):
            await h.server._on_send(dict(frame, optimistic_id="home-two", request_id="home-next"))
        await h.composite._run_worker()
        prior = await h.store.get_assistant_composite_route(stream_id=COMPOSITE_CHAT, input_identity="home-one")
        assert prior["routing_state"] == "queued"
        assert await h.store.get_assistant_composite_route(stream_id=COMPOSITE_CHAT, input_identity="home-two") is None
        assert not h.tmux.inputs
    _run(tmp_path, journey, front_desk=True)


def test_proactive_updates_use_one_public_thread_and_keep_original_receipts(tmp_path):
    from test_assistant_owed import ROOT, auth, note
    from test_thread_registry import OPERATOR, UNKNOWN, command, configure, run, timeline

    async def body(h):
        await configure(h)
        await enable(h, "off")
        await h.route("reference")
        first, other = [(await command(h, "open", caller=auth(h), title=title))["thread_id"]
                        for title in ("First", "Other")]

        async def publish(key, *targets):
            fields = {"tags": list(targets)} if targets else {}
            return await h.composite.publish(note(h, key, ref="message:reference", **fields), actor_stream_id=ROOT)

        old = await publish("before")
        await h.ledger.request("setting.set", {"name": CUTOFF, "value": "on"}, OPERATOR)
        assert (await publish("before"))["event_id"] == old["event_id"]
        tag = "thread:" + first
        for i, targets in enumerate([(), ("idea",), ("thread:" + UNKNOWN,), (tag, "thread:" + other)]):
            with pytest.raises(ValueError, match="thread_writer_upgrade_required"):
                await publish("invalid-" + str(i), *targets)
        with pytest.raises(ValueError, match="thread_append_v2_disabled"):
            await publish("valid", tag)
        await h.ledger.request("setting.set", {"name": "thread.append.v2.enabled", "value": "on"}, OPERATOR)
        receipt = await publish("valid", tag, "issue")
        assert (await publish("valid", tag, "issue"))["event_id"] == receipt["event_id"]
        with pytest.raises(ValueError, match="assistant_publish_conflict"):
            await publish("valid", "thread:" + other)
        entry, = await timeline(h, first, kind="publication")
        assert entry["subject_id"] == "valid"
        assert not await timeline(h, other, kind="publication")
        assert len(await h.answers()) == 2
    run(tmp_path, body)


@pytest.mark.parametrize("change", ["finish", "defer", "merge", "audience"])
def test_fresh_proactive_post_rechecks_destination_at_commit(tmp_path, monkeypatch, change):
    from test_assistant_owed import ROOT, auth, note
    from test_thread_lifecycle import decision
    from test_thread_registry import OPERATOR, command, configure, run
    from test_thread_wake import FUTURE

    async def body(h):
        await configure(h)
        await h.route("reference")
        for setting in (CUTOFF, "thread.append.v2.enabled"):
            await h.ledger.request("setting.set", {"name": setting, "value": "on"}, OPERATOR)
        source, target = [(await command(h, "open", caller=auth(h), title=title))["thread_id"]
                          for title in ("Review", "Survivor")]

        async def publish(key):
            message = note(h, key, ref="message:reference", tags=["thread:" + source])
            return await h.composite.publish(message, actor_stream_id=ROOT)

        prior = await publish("earlier")
        assert (await command(h, "show", source))["state"] == "open"
        commit = h.store.commit_attachment_publication

        async def change_before_commit(*args):
            if change == "audience":
                h.ledger.public_append_standing_checker = lambda conn, identity: identity == source
            elif change == "merge":
                survivor = await command(h, "show", target)
                await decision(h, change, source, "change", survivor_id=target,
                               expected_survivor_revision=survivor["revision"])
            else:
                fields = {"due_at": FUTURE} if change == "defer" else {"evidence": "Complete"}
                await decision(h, change, source, "change", **fields)
            return await commit(*args)

        error = "thread_public_append_unauthorized" if change == "audience" else "thread_transition_invalid"
        with monkeypatch.context() as patch:
            patch.setattr(h.store, "commit_attachment_publication", change_before_commit)
            with pytest.raises(ValueError, match=error):
                await publish("late")
        if change != "audience":
            assert (await publish("earlier"))["event_id"] == prior["event_id"]
        assert len(await h.answers()) == 1
        assert [p["publication_key"] for p in await h.publications("")] == ["earlier"]
        assert not await h.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_thread_tags WHERE subject_kind='publication' AND subject_id='late'").fetchone())

    run(tmp_path, body)


def test_cutoff_holds_already_selected_home_dispatch_and_recovery(tmp_path):
    from test_thread_registry import OPERATOR, run

    async def body(h):
        route = await h.route("selected", delivery="intent")
        calls = []

        async def dispatch(item):
            calls.append(item["dispatch_id"])
            return {"delivery": "landed"}

        h.composite.dispatch = dispatch
        await h.ledger.request("setting.set", {"name": CUTOFF, "value": "on"}, OPERATOR)
        await h.composite._dispatch_one(route)
        await h.composite.redeliver_carried(route)
        assert calls == []
        saved = await h.store.find_assistant_composite_route_by_dispatch(route["dispatch_id"])
        assert saved["delivery_state"] == "intent"
    run(tmp_path, body)


def test_preexisting_reply_settles_only_in_its_original_group(tmp_path):
    _check_preexisting_reply(tmp_path, classified=False)


def test_classified_reply_replays_without_tags_after_restart(tmp_path):
    _check_preexisting_reply(tmp_path, classified=True)


def _check_preexisting_reply(tmp_path, *, classified):
    from test_assistant_owed import ROOT, auth, reply
    from test_thread_registry import OPERATOR, command, configure, run, tag, timeline

    async def body(h):
        await configure(h)
        route = await h.route("existing")
        first, other = [(await command(h, "open", caller=auth(h), title=title))["thread_id"]
                        for title in ("First", "Other")]
        if classified:
            await h.ledger.request("setting.set", {"name": "thread.first_reply_enforcement", "value": "on"}, OPERATOR)
            result = await h.composite.classify(dict(dispatch_id=route["dispatch_id"], request_id="classify",
                _auth_context=auth(h), inputs={route["input_identity"]: {"tags": ["thread:" + first]}}),
                actor_stream_id=ROOT)
            assert result["status"] == "committed"
        else:
            await tag(h, "existing", first)
        await h.ledger.request("setting.set", {"name": CUTOFF, "value": "on"}, OPERATOR)
        if not classified:
            with pytest.raises(ValueError, match="thread_writer_upgrade_required"):
                await h.composite.publish(reply(h, route, tags=["thread:" + other]), actor_stream_id=ROOT)
            assert not await h.answers()
        message = reply(h, route) if classified else reply(h, route, tags=["thread:" + first])
        result = await h.composite.publish(message, actor_stream_id=ROOT)
        if classified:
            assert h.store.stop()
            h.store.start()
        assert (await h.composite.publish(message, actor_stream_id=ROOT))["duplicate"]
        if classified:
            with pytest.raises(ValueError, match="assistant_publication_idempotency_conflict"):
                await h.composite.publish(dict(message, message="Changed answer"), actor_stream_id=ROOT)
            with pytest.raises(ValueError, match="assistant_publish_conflict"):
                await h.composite.publish(dict(message, tags=["thread:" + other]), actor_stream_id=ROOT)
        entry, = await timeline(h, first, kind="publication")
        assert entry["subject_id"] == result["publication_key"]
        assert len(await h.answers()) == 1
    run(tmp_path, body)


def test_mirror_cannot_add_unthreaded_prose_after_cutoff(tmp_path):
    import asyncio
    from assistant_composite import AssistantComposite
    from test_assistant_prose_mirror import _config, _operator_trigger, _append, _answer_rows

    async def body():
        store = Store(str(tmp_path / "mirror.db"))
        store.start()
        try:
            root = await store.open_session("fixture-root", "visible", provider="codex", pane_pid="4242")
            composite = AssistantComposite(store, config=_config(root["session_generation"]))
            await composite.ensure_projection()
            await _operator_trigger(store, composite)
            await store.put(CUTOFF, "on")
            await _append(store, "unbound")
            assert not await _answer_rows(store)
        finally:
            await composite.stop()
            store.stop()
    asyncio.run(body())


def test_lane_update_reuses_its_publication_and_thread(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import COMPOSITE_CHAT
    from test_thread_answer import seat
    from test_thread_lane_continuity import mapped
    from test_thread_registry import timeline
    from thread_filing import _file_publication

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        lane, _ = await mapped(h)
        await cutoff(h)
        message = {"type": "assistant.operation", "request_id": "update", "composite_stream_id": COMPOSITE_CHAT,
                   "operation": "work_lane.update", "_auth_context": seat(h, SEAT_A),
                   "lane_id": lane, "expected_lane_version": 1,
                   "payload": {"kind": "milestone", "source_id": "proof", "summary": "Local checks passed"}}
        result = await h.composite.operation(message, actor_stream_id=SEAT_A)
        assert (await h.composite.operation(message, actor_stream_id=SEAT_A))["duplicate"]
        key = result["update"]["update_id"]

        def file(conn):
            with conn:
                row = conn.execute("SELECT * FROM v2_assistant_composite_publications WHERE publication_key=?",
                                   (key,)).fetchone()
                _file_publication(conn, row, COMPOSITE_CHAT)

        await h.ledger.write(file)
        await h.ledger.write(file)
        entries = await timeline(h, h.thread, kind="lane_update")
        assert [e["subject_id"] for e in entries] == [key]
        assert entries[0]["pointer"]["lane_event_id"] == "update"
    _run(tmp_path, journey, front_desk=True)


def test_primary_home_navigation_tracks_the_cutoff_across_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "home.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h, "off")

        def switched():
            return h.composite.project_session({})["capabilities"].get("thread_home_v2") is True

        assert not switched()
        await enable(h)
        assert not switched()
        await cutoff(h)
        assert switched()
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        assert switched()
        await enable(h, "off")
        assert switched()
        await cutoff(h, "off")
        assert not switched()
    _run(tmp_path, journey, front_desk=True)
