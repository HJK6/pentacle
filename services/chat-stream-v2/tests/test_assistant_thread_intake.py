"""Public assistant routing through the writer, notice queue and planner launch."""

import pytest

import thread_tags as tags
from outbound_notices import OutboundNoticeQueue
from sessions import VerbError
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_assistant_home_protection import seat
from test_home_idea_chat import CODEX, home as discussion, planner, seeded_start
from test_thread_direct import native_event, prepare
from test_thread_home_route import Fenced, classify, desk_answer, journey_of, mark, new_lead, pending, query, reply, say
from test_thread_record import opened, rpc
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def ordinary(tmp_path, monkeypatch, check):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        h.ledger = h.composite.thread_ledger

        async def deliver(row):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        h.thread = await opened(h, "Playback")
        h.lead = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
        await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SEAT_B)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as client:
            await check(h, client)

    _run(tmp_path, journey, front_desk=True)


async def classify_twice(h, row, spec):
    key = row["input_identity"]
    async with seat(h, SEAT_A) as desk:
        args = dict(dispatch_id=row["dispatch_id"], request_id="classify:" + key, inputs={key: spec})
        first = await desk("assistant.classify", **args)
        assert first.get("status") == "committed", first
        replay = await desk("assistant.classify", **args)
        assert replay.get("status") == "replayed", replay
        assert first.get("delegated") == replay.get("delegated")
        return first


async def recipients(h, text, *, instruction=None):
    transport = Fenced(h.store)
    queue = OutboundNoticeQueue(h.store, transport)
    await queue.drain_once(force=True)
    await queue.drain_once(force=True)
    if instruction:
        body, = [body for _, body in transport.pasted if instruction in body and text in body]
        h.post_key = body.split(" --key ", 1)[1].split()[0]
    return sorted(stream for stream, body in transport.pasted if text in body)


@pytest.mark.parametrize("case", ["single", "two", "disabled", "withdrawn", "parked"])
def test_fresh_thread_delivery(tmp_path, monkeypatch, case):
    async def check(h, client):
        targets = ["thread:" + h.thread]
        if case in ("two", "withdrawn", "parked"):
            second = await opened(h, "Captions")
            await new_lead(h, second)
            targets.append("thread:" + second)
        if case == "disabled":
            await rpc(h, "setting.set", name=tags.LEAD_MODE, value="off")
        for key in ("first", "second"):
            text = "Check the ending " + key
            frame = dict(stream_id=COMPOSITE_CHAT, msg_id=key, request_id="send-" + key, message=text)
            sent = await client.rpc("send", **frame)
            await h.composite._run_worker()
            row = await input_row(h, key)
            first = await classify_twice(h, row, dict(tags=targets))
            assert (await client.rpc("send", **frame))["receipt_id"] == sent["receipt_id"]
            await h.composite._run_worker()
            if case == "withdrawn":
                await rpc(h, "tag.remove", subject="operator_message:" + key, tag=targets[1])
            if case == "parked" and key == "first":
                await rpc(h, "thread.park", thread_id=second)
            expected = {"single": [SEAT_B], "disabled": [], "two": [SEAT_B, "fixture:second"],
                        "withdrawn": [SEAT_B], "parked": [SEAT_B]}[case]
            assert await recipients(h, text) == sorted(expected)
            stored = await query(h, """SELECT target_id FROM v2_thread_tags WHERE subject_id=?
                AND target_kind='thread' AND retired_at IS NULL""", key)
            assert sorted("thread:" + row["target_id"] for row in stored) == sorted(targets[:1] if case == "withdrawn" else targets)
            if case == "two":
                copies = await query(h, """SELECT c.thread_id,n.delivered_at FROM v2_home_route_copies c
                    JOIN v2_outbound_notices n USING(notice_id) WHERE message_id=?""", key)
                assert sorted("thread:" + c["thread_id"] for c in copies if c["delivered_at"]) == sorted(targets)
            if case == "single":
                assert [d["message_id"] for d in first["delegated"]] == [key]
                await desk_answer(h, row, error="thread_lead_holds_reply")
                await reply(h, "final", key)
                await desk_answer(h, row, error="thread_lead_holds_reply")
            else:
                assert not first.get("delegated")
                await desk_answer(h, row)
    ordinary(tmp_path, monkeypatch, check)


@pytest.mark.usefixtures("legacy_home_decisions")
def test_continue_thread_needs_its_association(tmp_path, monkeypatch):
    async def check(h, client):
        await rpc(h, "setting.set", name=tags.HOME_DISCUSSIONS, value="enforce")
        row, own = await say(h, client, "followup")
        view = await pending(h, row)
        decision = dict(kind="continue", reference="thread:" + h.thread)
        await classify(h, row, own, dict(home_decision=decision, **mark()), error="assistant_mark_thread_mismatch")
        assert all(word in view["classification_instructions"] for word in
                   ["issue", "idea", "management", "about_thread_ids", "delegated"])
        assert (await classify(h, row, own, dict(home_decision=decision, **mark(h.thread))))["delegated"]
    journey_of(tmp_path, monkeypatch, check)


@pytest.mark.parametrize("mode", [
    "reply", "post", "correct_queued", "correct_landed", "no_lead",
    "posted_cleared", "posted_followup", "posted_dashboard", "posted_registered", "other_thread",
])
@pytest.mark.usefixtures("legacy_home_decisions")
def test_mixed_home_input_keeps_both_destinations(tmp_path, monkeypatch, mode):
    import machines
    from test_thread_home_route import home, switch
    monkeypatch.chdir(tmp_path)
    # Match the simulated Claude pane even when only Codex is installed on the test host.
    local = machines.MachineConfig("local", None, claude_bin="/bin/echo", codex_bin="/bin/echo")
    monkeypatch.setattr(machines, "load_machines", lambda: (local,))

    async def journey(h):
        await home(h, monkeypatch)
        assert await h.store.get(tags.HOME_ROUTE) is None
        await switch(h, "on")
        if mode in ("no_lead", "posted_registered"):
            await rpc(h, "thread.lead.clear", thread_id=h.thread)
        if mode == "posted_registered":
            await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        if mode == "post":
            await rpc(h, "setting.set", name=tags.LEAD_PUBLISH_MODE, value="post")
        await rpc(h, "setting.set", name=tags.HOME_DISCUSSIONS, value="enforce")
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as client:
            proposal = "Could we add a transcript?"
            text = "The ending is silent. " + proposal
            row, own = await say(h, client, "mixed", text)
            decision = dict(kind="new_discussion", title="Transcript", quotes=[proposal], attachment_ids=[])
            spec = dict(tags=["thread:" + own, "issue", "idea"], home_decision=decision, **mark(h.thread))
            if mode == "other_thread":
                other = await opened(h, "Captions")
                await new_lead(h, other)
                spec.update(mark(h.thread, other))
                await classify_twice(h, row, spec)
                await recipients(h, text, instruction="thread-ledger thread post " + h.thread)
                await rpc(h, "thread.post", h.lead, thread_id=h.thread, key=h.post_key, message="Checking sound.")
                handoff, = (await pending(h, row))["home_handoffs"]
                assert handoff["acknowledge_threads"] == ["Captions"]
                assert not handoff.get("answer_here_threads")
                await rpc(h, "thread.lead.clear", thread_id=other)
                handoff, = (await pending(h, row))["home_handoffs"]
                assert not handoff.get("acknowledge_threads")
                assert handoff["answer_here_threads"] == ["Captions"]
                return
            result = await classify_twice(h, row, spec)
            if mode == "no_lead":
                assert await recipients(h, text) == []
                view = await pending(h, row)
                handoff, = view["home_handoffs"]
                assert not handoff.get("acknowledge_threads")
                assert handoff["answer_here_threads"] == ["Colors"]
                assert "Answer the parts for answer_here_threads yourself in the acknowledgment" in handoff["instruction"]
                return
            if mode != "correct_queued":
                assert await recipients(h, text, instruction="thread-ledger thread post") == [SEAT_B]
            if mode.startswith("correct_"):
                async with seat(h, SEAT_A) as desk:
                    corrected = await desk("assistant.classify", dispatch_id=row["dispatch_id"],
                                           request_id="classify:mixed", correct=True, expected_revision=1,
                                           inputs={"mixed": {"tags": ["thread:" + own, "issue"],
                                                             "home_decision": {"kind": "direct_action",
                                                                               "reason": "Only the defect remains."}}})
                    assert corrected.get("status") == "corrected", corrected
                assert not (await pending(h, row)).get("home_handoffs")
                assert await recipients(h, text) == []
                if mode == "correct_landed":
                    with pytest.raises(VerbError, match="thread_reply_superseded"):
                        await rpc(h, "thread.post", h.lead, thread_id=h.thread, key=h.post_key, message="Stale.")
                await desk_answer(h, row)
                return
            handoff, = (await pending(h, row))["home_handoffs"]
            assert handoff["acknowledge_threads"] == ["Colors"]
            extra = {}
            if mode == "posted_followup":
                plan = await h.composite.owed.request("reconcile", {"home_thread_id": own}, h.desk)
                await h.composite.owed.request("reconcile", {"home_thread_id": own, "apply_digest": plan["digest"]}, h.desk)
                monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", "1")
                extra = dict(owes="Report the sound check", owes_due="+1h")
            if mode in ("posted_dashboard", "posted_registered"):
                from test_send_dashboard_link import _catalog
                monkeypatch.setattr(h.ledger.server, "_dashboard_catalog_boards", _catalog(), raising=False)
                extra = dict(dashboard_link={"dashboard": "fixture-adapter"})
            posted = await rpc(h, "thread.post", h.lead, thread_id=h.thread, key=h.post_key, message="Checking sound.", **extra)
            assert posted["publication_key"]
            if mode == "posted_registered":
                saved, = await query(h, "SELECT stream_id FROM v2_assistant_composite_publications WHERE publication_key=?",
                                     posted["publication_key"])
                assert saved["stream_id"] == SEAT_B
            if mode.startswith("posted_"):
                handoff, = (await pending(h, row))["home_handoffs"]
                assert not handoff.get("acknowledge_threads")
                assert not handoff.get("answer_here_threads")
                await rpc(h, "thread.lead.clear", thread_id=h.thread)
                handoff, = (await pending(h, row))["home_handoffs"]
                assert not handoff.get("acknowledge_threads")
                assert not handoff.get("answer_here_threads")
                return
            replay = await rpc(h, "thread.post", h.lead, thread_id=h.thread, key=h.post_key, message="Checking sound.")
            assert replay["publication_key"] == posted["publication_key"]
            assert not result.get("delegated")
            stored = await query(h, "SELECT target_kind FROM v2_thread_tags WHERE subject_id='mixed' AND retired_at IS NULL")
            assert sorted(tag["target_kind"] for tag in stored) == ["idea", "issue", "thread"]
            handoff, = (await pending(h, row))["home_handoffs"]
            assert handoff["missing"] == "acknowledgment"
            assert not handoff.get("acknowledge_threads") and not handoff.get("answer_here_threads")
            h.planner_provider = "claude"
            pane = planner(h, tmp_path, monkeypatch)
            async with seat(h, SEAT_A) as desk:
                dispatch = row["dispatch_id"]
                ack = await desk("assistant.publish", request_id="publish:" + dispatch + ":ack",
                                 composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch, reply_to_message_id="mixed",
                                 response_state="acknowledged", publish_kind="status", message="Colors will check sound. Opening the transcript proposal.")
                assert ack.get("event_id"), ack
                for _ in range(2):
                    opened_chat = await desk("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)
                    assert opened_chat.get("thread_id") and opened_chat["thread_id"] != h.thread
                target = opened_chat["chat"]["stream_id"]
                assert pane.created == h.inputs_at(target) == 1
                assert [body for name, body in h.tmux.inputs if name == target.split(":", 1)[1]] == [proposal]
                await native_event(h, target, "Transcript options", "assistant", "idea-reply")
                await h.ledger.filing.tick()
                linked, = (await pending(h, row))["home_handoffs"]
                assert linked["final_message"].endswith("Transcript options")
                assert "Checking sound" not in linked["final_message"]
                final = await desk("assistant.publish", request_id="publish:" + dispatch,
                                   composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                                   reply_to_message_id="mixed", response_state="final", publish_kind="prose",
                                   message=linked["final_message"], owes="none")
                assert final.get("event_id"), final
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("incident", ["desk", "peer", "ended", "unproved", "operator", "none"])
def test_first_final_after_tell(tmp_path, monkeypatch, incident):
    async def journey(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        start = await seeded_start(h, dispatch, classify, publish)
        launched = await start("first")
        target = launched["chat"]["stream_id"]
        if incident == "ended":
            from codex_rollout_norm import normalize_codex_rollout_record
            host, name = target.split(":", 1)
            event, = normalize_codex_rollout_record(
                {"type": "event_msg", "timestamp": tags.timestamp(),
                 "payload": {"type": "task_complete", "turn_id": "opening"}},
                host=host, session_name=name, session_id="native-" + name)
            assert event["raw"]["source_session_identity"] == "native-" + name
            await h.store.append_session_event(target, event, identity="ended", limit=100)
        if incident in ("desk", "peer", "ended"):
            origin = SEAT_A if incident == "desk" else SEAT_B
            result = await h.tell(to_stream_id=target, from_stream_id=origin,
                                  _auth_context=h.peer(stream_id=origin, session_generation=h.gen[origin]),
                                  tell_id="note", text="Your review is due.")
            assert result.get("submission_confirmed"), result
        elif incident in ("unproved", "operator"):
            text = "Second question" if incident == "operator" else f"[from {SEAT_A}] [tell:note]\nYour review is due."
            await native_event(h, target, text, "user", "extra")
        await native_event(h, target, "The first answer", "assistant", "answer")
        await h.filing.tick()
        info = await desk("assistant.pending-replies", dispatch_id=dispatch)
        entry, = info["home_handoffs"]
        if incident in ("desk", "peer", "none"):
            assert len(await query(h, "SELECT 1 FROM v2_thread_native_members WHERE stream=?", target)) == 1
            assert entry["missing"] == "linked_final"
            assert entry["final_message"].endswith("The first answer")
            done = await publish(message=entry["final_message"])
            assert done["event_id"]
            assert (await publish(message=entry["final_message"]))["event_id"] == done["event_id"]
        else:
            assert not entry.get("final_message")
    discussion(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("route", [tags.DEFAULTS[tags.PLANNER], CODEX])
def test_codex_only_planner_availability(tmp_path, monkeypatch, route):
    """An unavailable saved choice cannot earn an opening, a lead or a linked answer."""
    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        spawn = h.server._on_spawn

        async def codex_only(msg):
            if msg["provider"] != "codex":
                return {"type": "spawn.error", "error_code": "provider_unavailable"}
            return await spawn(msg)

        monkeypatch.setattr(h.server, "_on_spawn", codex_only)
        start = await seeded_start(h, dispatch, classify, publish)
        if route == CODEX:
            first = await start("first")
            assert first["thread_id"] and pane.created == 1
            return
        with pytest.raises(ValueError, match="thread_spawn_unavailable"):
            await start("first")
        info = await desk("assistant.pending-replies", dispatch_id=dispatch)
        entry, = info["home_handoffs"]
        assert entry["failure"] == "launch: thread_spawn_unavailable"
        assert not entry["receipt_id"] and not entry["thread_id"] and not entry.get("final_message")
        assert not pane.created and not h.tmux.inputs

    discussion(tmp_path, monkeypatch, journey, planner_route=route)


def test_default_batch_keeps_distinct_subjects_and_only_delivers_thread_inputs(tmp_path, monkeypatch):
    """Exercise the service boundary. The assistant's subject choices are supplied here."""
    async def check(h, client):
        proposal = await opened(h, "Transcripts")
        existing, new = "thread:" + h.thread, "thread:" + proposal
        subjects = {
            "named": ["Playback needs a sound check.", [existing]],
            "bug": ["The editor cuts off the toolbar.", ["lane:wl-editor", "issue"]],
            "new": ["I would like a transcript.", [new, "idea"]],
            "both": ["Silent ending in Playback. Add a transcript too.", [existing, new, "issue", "idea"]],
            "question": ["How many days are in a year?", ["general_question"]],
            "admin": ["Check the worker count.", ["management"]],
        }
        for key, (text, _) in subjects.items():
            sent = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=key, request_id=key, message=text)
            assert sent.get("receipt_id"), sent
        await h.composite._run_worker()
        row = await input_row(h, "named")
        view = await pending(h, row)
        assert set(view["pending_inputs"]) == set(subjects)
        inputs = {key: {"tags": targets} for key, (_, targets) in subjects.items()}
        async with seat(h, SEAT_A) as desk:
            for status in ("committed", "replayed"):
                response = await desk("assistant.classify", dispatch_id=row["dispatch_id"], request_id="batch",
                                      inputs=inputs)
                assert response.get("status") == status, response
                assert [item["message_id"] for item in response["delegated"]] == ["named"]
        for key, (_, targets) in subjects.items():
            rows = await query(h, """SELECT target_kind,target_id FROM v2_thread_tags
                WHERE subject_kind='operator_message' AND subject_id=? AND retired_at IS NULL""", key)
            assert sorted(r["target_kind"] + (":" + r["target_id"] if r["target_id"] else "")
                          for r in rows) == sorted(targets)
        assert await recipients(h, "") == [SEAT_B, SEAT_B]
        notices = await query(h, """SELECT body,delivered_at FROM v2_outbound_notices
            WHERE kind='thread_delivery' AND recipient_stream_id=?""", SEAT_B)
        assert len(notices) == 2 and all(n["delivered_at"] for n in notices)
        assert sorted(key for key, (text, _) in subjects.items() for n in notices if text in n["body"]) == ["both", "named"]
        await reply(h, "final", "named")
        for key in subjects:
            if key != "named":
                await desk_answer(h, await input_row(h, key))
        day = await rpc(h, "home.routes", since="2020-01-01T00:00:00Z")
        by_id = {item["message_id"]: item for item in day["messages"]}
        assert {key: item["answered_by"] for key, item in by_id.items()} == {
            key: "lead" if key == "named" else "desk" for key in subjects}
        copy, = by_id["both"]["copies"]
        assert copy["landed_at"] and copy["thread_id"] == h.thread and not copy["duty"]
    ordinary(tmp_path, monkeypatch, check)
