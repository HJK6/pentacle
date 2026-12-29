"""A continuing Home request keeps its first answer and one explicit completion."""
import pytest

from test_home_handover import WORDS, pump
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import SEAT_B, classify, history, journey_of, pending, query, rpc, say
from thread_filing import ThreadLedgerFiling

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.fixture(autouse=True)
def historical_admissions(monkeypatch):
    """Before service-owned follow-ups, new parts did not carry the protocol marker."""
    import home_handover
    monkeypatch.setattr(home_handover, "NEW_PART", {})


async def deliver(h, client, monkeypatch, ongoing=True):
    await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
    install_transcript(h, monkeypatch)
    row, own = await say(h, client, "build", text=WORDS)
    await classify(h, row, own, {"places": [h.thread], **({"ongoing": True} if ongoing else {})})
    await pump(h)
    part, = (await pending(h, row))["home_parts"]
    return row, part["request_id"]


async def first(h):
    await native_event(h, SEAT_B, "Started", "assistant", "first")
    await ThreadLedgerFiling(h.ledger).tick()
    await pump(h)


def result(request):
    return dict(thread_id="mine", key="done", message="Finished", result_for=request)


@pytest.mark.parametrize("promises", ["0", "1"])
@pytest.mark.parametrize("ongoing", [False, True])
def test_result_after_restart(tmp_path, monkeypatch, promises, ongoing):
    from store import Store
    import test_send_semantics
    from test_thread_overlap import restart

    monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", promises)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "store.db")))

    async def body(h, client):
        row, request = await deliver(h, client, monkeypatch, ongoing)
        wire, = [text for name, text in h.tmux.inputs if name == SEAT_B.split(":")[1]]
        assert ("--result-for " + request in wire) == ongoing
        source, = [e for e in await h.store.fetch_session_event_tail(SEAT_B, limit=10) if e["kind"] == "USER"]
        assert source["text"] == WORDS
        args = result(request)
        with pytest.raises(ValueError, match="home_result_unavailable"):
            await h.ledger.request("thread.post", args, h.lead)
        # Upgrade an already landed old handover before its first answer.
        import home_handover
        monkeypatch.setattr(home_handover, "NEW_PART", {"service_result": True})
        await first(h)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        shown = await rpc(h, "thread.show", h.lead, thread_id="mine")
        entry, = shown["home_results"]
        assert entry["pending"] is ongoing and entry["request_id"] == request
        assert "--result-for " + request in entry["command"]
        if ongoing:
            assert entry["command"] in wire
            assert (await pending(h, row))["home_parts"][0]["state"] == "result_open"
            with pytest.raises(ValueError, match="home_result_pending"):
                await h.ledger.request("thread.finish", dict(thread_id=h.thread), h.desk)
        posted = await rpc(h, "thread.post", h.lead, **args)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        retry = await rpc(h, "thread.post", h.lead, **{**args, "thread_id": h.thread})
        assert retry["duplicate"] and retry["home_event_id"] == posted["home_event_id"]
        assert retry["event_id"] == posted["event_id"]
        for changes in (dict(key="other"), dict(message="Changed")):
            with pytest.raises(ValueError, match="thread_post_conflict"):
                await h.ledger.request("thread.post", {**args, **changes}, h.lead)
        await pump(h)
        assert (await pending(h, row))["home_parts"][0]["state"] == "answered"
        events = await history(client, include_thread_origins=True)
        replies = [e for e in events if e.get("reply_to_message_id") == "build"]
        assert [e["text"] for e in replies] == ["Started", "Finished"]
        for e in replies:
            origin = e["raw"]["thread_origin"]
            assert origin["thread_id"] == h.thread and origin["handover"]
            assert origin["parent"]["message_id"] == "build"
        assert not await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")
        assert h.inputs_at(SEAT_B) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("early", [False, True])
def test_repair_unlinked_post(tmp_path, monkeypatch, early):
    async def body(h, client):
        _, request = await deliver(h, client, monkeypatch, False)
        if not early:
            await first(h)
        prior = await rpc(h, "thread.post", h.lead, thread_id=h.thread, key="done", message="Finished")
        if early:
            await first(h)
            with pytest.raises(ValueError, match="home_result_unavailable"):
                await h.ledger.request("thread.post", result(request), h.lead)
            return
        new = await rpc(h, "thread.post", h.lead, **result(request))
        assert new["event_id"] == prior["event_id"] and new["home_event_id"]
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE publication_key LIKE 'thread-post:%:done'")) == 1
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE publication_key LIKE 'home-result-%'")) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("cause", ["take-back", "lead", "off"])
def test_result_return_is_visible_and_final(tmp_path, monkeypatch, cause):
    import thread_tags

    async def body(h, client):
        row, request = await deliver(h, client, monkeypatch)
        await first(h)
        if cause == "take-back":
            await rpc(h, "thread.take-back", h.desk, message_id="build", reason="lead_unreachable")
        elif cause == "off":
            await rpc(h, "setting.set", h.desk, name=thread_tags.HOME_ROUTE, value="off")
            await rpc(h, "setting.set", h.desk, name=thread_tags.HOME_ROUTE, value="on", ruling_message_id="build")
        else:
            await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
        await pump(h)
        await pump(h)
        if cause == "lead":
            await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        with pytest.raises(ValueError, match="home_result_unavailable"):
            await h.ledger.request("thread.post", result(request), h.lead)
        assert (await pending(h, row))["home_parts"][0]["state"] == "result_returned"
        note, = await query(h, "SELECT body FROM v2_outbound_notices WHERE kind='thread_lead_return'")
        assert "build" in note["body"] and "result" in note["body"]
        from test_thread_home_route import Fenced, OutboundNoticeQueue, SEAT_A
        transport = Fenced(h.store)
        queue = OutboundNoticeQueue(h.store, transport)
        await queue.drain_once(force=True)
        await queue.drain_once(force=True)
        assert [to for to, text in transport.pasted if request in text and h.thread in text] == [SEAT_A]
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='build'")) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_joint_answer_to_two_home_inputs_stays_private(tmp_path, monkeypatch):
    async def body(h, client):
        one, _ = await deliver(h, client, monkeypatch)
        two, own = await say(h, client, "update", text="Also include Tuesday")
        await classify(h, two, own, {"places": [h.thread], "ongoing": True})
        await pump(h)
        await first(h)
        await pump(h)
        for row in (one, two):
            part, = (await pending(h, row))["home_parts"]
            assert part["state"] == "returned" and part["reason"] == "unverified"
            with pytest.raises(ValueError, match="home_result_unavailable"):
                await h.ledger.request("thread.post", result(part["request_id"]), h.lead)
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id IN ('build','update')")
        assert len(await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")) == 2
        assert h.inputs_at(SEAT_B) == 2
    journey_of(tmp_path, monkeypatch, body)


def test_new_planner_knows_request_before_registration(tmp_path, monkeypatch):
    from test_home_idea_chat import CODEX, planner

    async def body(h, client):
        import thread_tags
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=thread_tags.PLANNER, value=CODEX)
        planner(h, tmp_path, monkeypatch)
        row, own = await say(h, client, "new", text="Prepare an itinerary")
        await classify(h, row, own, {"places": [{"new": "Travel"}], "ongoing": True})
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions WHERE input_id='new'")
        target = item["target"]
        wire, = [text for name, text in h.tmux.inputs if name == target.split(":")[1]]
        assert "--result-for " + item["send_key"] in wire
        original, = [e for e in await h.store.fetch_session_event_tail(target, limit=10) if e["kind"] == "USER"]
        assert original["text"] == "Prepare an itinerary"
        part, = (await pending(h, row))["home_parts"]
        filing, = await query(h, "SELECT happened_at FROM v2_thread_filing_state WHERE source='reply' AND subject_id=?", item["send_key"])
        import home_handover
        saved = await h.store.read_feature(lambda c: home_handover.read(c, h.ledger.composite_stream, "new"))
        assert saved["parts"][0]["landed_at"] == filing["happened_at"]
        await native_event(h, target, "Starting that", "assistant", "planner-answer")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        lead = h.peer(stream_id=target, session_generation=item["target_generation"])
        entry, = (await rpc(h, "thread.show", lead, thread_id="mine"))["home_results"]
        assert entry["command"] in wire
        assert (await rpc(h, "thread.post", lead, **result(part["request_id"])))["home_event_id"]
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("take", [False, True])
def test_two_places_are_independent(tmp_path, monkeypatch, take):
    from test_assistant_composite_addressing import SENDER
    from test_thread_home_route import opened

    async def body(h, client):
        install_transcript(h, monkeypatch)
        leads = {h.thread: SEAT_B, await opened(h, "Second"): SENDER}
        for thread, target in leads.items():
            await rpc(h, "thread.lead.set", h.desk, thread_id=thread, stream=target)
        row, own = await say(h, client, "both", text=WORDS)
        await classify(h, row, own, {"places": list(leads), "ongoing": True})
        await pump(h)
        parts = (await pending(h, row))["home_parts"]
        for part in parts:
            target = leads[part["thread_id"]]
            wire, = [text for name, text in h.tmux.inputs if name == target.split(":")[1]]
            assert "only your part" in wire and "--result-for " + part["request_id"] in wire
            assert sum(p["request_id"] in wire for p in parts) == 1
            await native_event(h, target, "First " + target, "assistant", "first-" + target)
            await ThreadLedgerFiling(h.ledger).tick()
            await pump(h)
        if take:
            action = dict(message_id="both", reason="lead_unreachable")
            for invalid in ("", None, "thr-" + "0" * 32):
                with pytest.raises(ValueError, match="home_result_unavailable"):
                    await h.ledger.request("thread.take-back", {**action, "thread_id": invalid}, h.desk)
            for _ in range(2):
                taken = await rpc(h, "thread.take-back", h.desk, **action, thread_id=h.thread)
                assert taken.get("thread_id") == h.thread and taken["message_id"] == "both"
                assert h.thread in taken["text"] and "result" in taken["text"]
        for part in parts:
            target = leads[part["thread_id"]]
            actor = h.peer(stream_id=target, session_generation=h.gen[target])
            args = result(part["request_id"])
            if target == SEAT_B and take:
                with pytest.raises(ValueError, match="home_result_unavailable"):
                    await h.ledger.request("thread.post", args, actor)
            else:
                assert (await rpc(h, "thread.post", actor, **args))["home_event_id"]
        await pump(h)
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='both'")) == 4 - take
        assert len(await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")) == int(take)
    journey_of(tmp_path, monkeypatch, body)


def test_post_cannot_link_two_originals(tmp_path, monkeypatch):
    async def body(h, client):
        _, a = await deliver(h, client, monkeypatch)
        await first(h)
        row, own = await say(h, client, "two", text="Now the return trip")
        await classify(h, row, own, {"places": [h.thread], "ongoing": True})
        await pump(h)
        b = (await pending(h, row))["home_parts"][0]["request_id"]
        await native_event(h, SEAT_B, "Also started", "assistant", "second-first")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        await rpc(h, "thread.post", h.lead, **result(a))
        with pytest.raises(ValueError, match="thread_post_conflict"):
            await h.ledger.request("thread.post", result(b), h.lead)
        assert (await pending(h, row))["home_parts"][0]["state"] == "result_open"
        await rpc(h, "thread.post", h.lead, **{**result(b), "key": "two"})
        with pytest.raises(ValueError, match="home_result_unavailable"):
            await h.ledger.request("thread.take-back", dict(message_id="two", thread_id=h.thread,
                                                           reason="lead_unreachable"), h.desk)
    journey_of(tmp_path, monkeypatch, body)


def test_proof_is_checked_before_a_result_can_be_written(tmp_path, monkeypatch):
    import home_discussion

    async def body(h, client):
        _, request = await deliver(h, client, monkeypatch)
        await first(h)
        bad = "home-input-" + "1" * 64
        with pytest.raises(ValueError, match="home_result_unavailable"):
            await h.ledger.request("thread.post", result(bad), h.lead)
        with pytest.raises(ValueError, match="thread_lead_unverified"):
            await h.ledger.request("thread.post", {**result(request), "thread_id": h.thread}, h.desk)
        principal = await h.store.read_feature(lambda c: home_discussion.source(c, h.ledger.composite_stream, "build")[1])
        h.server.operator_credential_registry.revoke(principal.removeprefix("operator:"))
        with pytest.raises(ValueError, match="home_result_unavailable"):
            await h.ledger.request("thread.post", result(request), h.lead)
        await pump(h)
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE publication_key LIKE 'thread-post:%'")
        assert len(await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_planner_wakes_after_commentary_and_links_one_result(tmp_path, monkeypatch, capsys):
    import asyncio
    import json
    import shlex
    from types import SimpleNamespace

    import machines
    import thread_tags
    from agent_orch.cli import main
    from test_codex_setup_opening import normalize
    from test_home_idea_chat import planner
    from test_thread_home_route import OutboundNoticeQueue
    from watch_wake import WatchWake

    async def body(h, client):
        h.planner_provider = "codex"
        pane = planner(h, tmp_path, monkeypatch)
        monkeypatch.setattr(machines, "load_machines", lambda: [
            SimpleNamespace(is_local=True, codex_bin="/bin/echo", claude_bin="/absent")])
        row, own = await say(h, client, "plan", text="Prepare an itinerary")
        await classify(h, row, own, {"places": [{"new": "Travel"}], "ongoing": True})
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions WHERE input_id='plan'")
        target, request = item["target"], item["send_key"]
        wire, = [text for name, text in h.tmux.inputs if name == target.split(":")[1]]
        original, = [e for e in await h.store.fetch_session_event_tail(target, limit=10) if e["kind"] == "USER"]
        assert original["text"] == "Prepare an itinerary"
        assert "agent-orch" not in str(original)

        async def answer(phase, text):
            event = normalize({"type": "response_item", "timestamp": thread_tags.timestamp(), "payload": {
                "type": "message", "id": phase, "role": "assistant", "phase": phase,
                "content": [{"type": "output_text", "text": text}]}}, target)
            await h.store.append_session_event(target, event, identity=phase, limit=100)
            await ThreadLedgerFiling(h.ledger).tick()
            await pump(h)

        # Use the normal planner launch identity and its own staged file, with
        # no second grant, injected peer, operator credential or configured wake.
        token_path, = pane.stages
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("AGENT_ORCH_WS_URL", f"ws://127.0.0.1:{h.server.port}")
        monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN_FILE", str(token_path))
        monkeypatch.setenv("PENTACLE_STREAM_ID", target)
        monkeypatch.setenv("AGENT_ORCH_STREAM_ID", target)

        async def run(command, expected=0):
            program, *args = shlex.split(command)
            assert program == "agent-orch"
            capsys.readouterr()
            code = await asyncio.to_thread(main, ["Finished" if a == "$RESULT" else a for a in args])
            assert code == expected
            return json.loads(capsys.readouterr().out)

        await answer("commentary", "Checking the dates.")
        post = (f'agent-orch thread-ledger thread post mine --key result-{request} '
                f'--result-for {request} --message "$RESULT"')
        refused = await run(post, expected=1)
        assert refused["error_code"] == "home_result_unavailable"
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE "
                               "publication_key LIKE 'thread-post:%' OR reply_to_message_id='plan'")
        assert not await query(h, "SELECT 1 FROM v2_watch_wake WHERE kind='wake' AND owner=?", target)
        assert "agent-orch wake " in refused["error"]
        guidance = refused["error"].split(": ", 1)[1]
        assert guidance in wire and post in guidance and "progress notes do not count" in guidance
        wake = guidance.split("`")[1]
        alarm = (await run(wake))["wake"]
        assert alarm["owner_generation"] == item["target_generation"]
        # The first alarm arrives while this turn is still busy. Use the real
        # notice queue and delivery proof, then rearm just before ending it.
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda stream: stream == target)
        queue = OutboundNoticeQueue(h.store, h.comms)
        watcher = WatchWake(h.store, h.sessions, queue, clock=lambda: alarm["due_at"])

        async def fire(expected):
            await watcher.wake_tick()
            await queue.drain_once(force=True)
            await watcher.wake_tick()
            await queue.drain_once(force=True)
            assert sum(alarm["note"] in text for _, text in h.tmux.inputs[1:]) == expected
            await ThreadLedgerFiling(h.ledger).tick()
            await pump(h)

        await fire(1)
        assert not (await run("agent-orch thread-ledger thread show mine --json")).get("home_results")
        previous = alarm
        alarm = (await run(wake))["wake"]
        assert alarm["state"] == "active" and alarm["id"] != previous["id"]
        assert alarm["due_at"] - alarm["registered_at"] == 60
        assert "thread show mine" in alarm["note"] and "another wake" in alarm["note"]
        assert guidance.index("prepare your first final answer") < guidance.index("last action") < guidance.index(wake)
        assert "--request-id" not in wake and 'run `' + post + '` once' in guidance
        await answer("final_answer", "I will prepare the itinerary.")
        await fire(2)
        shown = await run("agent-orch thread-ledger thread show mine --json")
        entry, = shown["home_results"]
        assert entry["pending"] and entry["command"] == post
        linked = await run(entry["command"])
        replay = await run(entry["command"])
        assert replay["duplicate"] and replay["home_event_id"] == linked["home_event_id"]
        assert replay["event_id"] == linked["event_id"]
        events = await history(client, include_thread_origins=True)
        assert [e["text"] for e in events if e.get("reply_to_message_id") == "plan"] == [
            "I will prepare the itinerary.", "Finished"]
        # The operator can also read the native stream, including notice rows.
        stream = await history(client, stream_id=target)
        wakes = [e["text"] for e in stream if "Timed wake:" in e.get("text", "")]
        assert len(wakes) == 2 and all(alarm["note"] in text and request not in text for text in wakes)
        timeline = await client.rpc("thread_ledger.timeline", thread=item["thread_id"], full=True)
        page = await client.rpc("thread_ledger.thread.show", thread_id=item["thread_id"])
        assert timeline["entries"] and page["type"] == "thread_ledger.thread.show.ok"
        public = json.dumps([events, stream, timeline, page])
        for private in ("agent-orch wake", "agent-orch thread-ledger", "--result-for", "home_result_unavailable"):
            assert private not in public
    journey_of(tmp_path, monkeypatch, body)


def test_early_guidance_requires_live_exact_delivery(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import home_discussion
    import home_results

    async def body(h, client):
        _, request = await deliver(h, client, monkeypatch)
        with pytest.raises(ValueError, match="^home_result_unavailable$"):
            await h.ledger.request("thread.post", result("home-forward-" + "f" * 64), h.lead)
        with pytest.raises(ValueError, match="^thread_lead_unverified$"):
            await h.ledger.request("thread.post", {**result(request), "thread_id": h.thread}, h.desk)
        with pytest.raises(ValueError, match="agent-orch wake") as error:
            await h.ledger.request("thread.post", result(request), h.lead)
        assert "--result-for " + request in str(error.value)
        with monkeypatch.context() as scope:
            scope.setattr(home_results.native, "_proof", lambda *args, **kwargs: ([], None))
            with pytest.raises(ValueError, match="^home_result_unavailable$"):
                await h.ledger.request("thread.post", result(request), h.lead)
        with monkeypatch.context() as scope:
            scope.setattr(home_results, "time", SimpleNamespace(time=lambda: float("inf")))
            with pytest.raises(ValueError, match="^home_result_unavailable$"):
                await h.ledger.request("thread.post", result(request), h.lead)
        principal = await h.store.read_feature(lambda c: home_discussion.source(c, h.ledger.composite_stream, "build")[1])
        h.server.operator_credential_registry.revoke(principal.removeprefix("operator:"))
        with pytest.raises(ValueError, match="^home_result_unavailable$"):
            await h.ledger.request("thread.post", result(request), h.lead)
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE publication_key LIKE 'thread-post:%'")
    journey_of(tmp_path, monkeypatch, body)


def test_result_hints_are_private():
    from message_envelopes import has_home_hint
    from store import _private_provider_spans

    for hint in ("\n[Service: after your first answer, set RESULT to your finished work and run ",
                 "\n[Service: first set a wake to continue ",
                 "\n[Service: prepare your first final answer. "):
        note = hint + "example.]"
        assert has_home_hint("User words" + note)
        assert note.strip() in _private_provider_spans(["User words" + note])
