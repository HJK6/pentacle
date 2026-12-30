"""Home forwards whole messages. A lead's ordinary native final is its only reply."""
import json
import time

import pytest

from test_assistant_composite_addressing import SENDER, SEAT_A
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import (COMPOSITE_CHAT, SEAT_B, classify, desk_answer, direction, history,
                                    journey_of, new_lead, opened, pending, query, rpc, say, switch)
from thread_filing import ThreadLedgerFiling

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
WORDS = "  Blue 🌊 is missing.\nCan we also add green?  "
PRIVATE = (". Answer only what the user asks. Unless they ask about it, never mention your own record keeping in this chat: "
           "records, saving, labels, lanes, the desk or closing.]")


async def pump(h, *, expire=False):
    from home_handover import drain
    await drain(h.ledger, now=time.time() + 90000 if expire else None)


@pytest.mark.parametrize("two", [False, True])
def test_whole_message_and_native_answer(tmp_path, monkeypatch, two):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        install_transcript(h, monkeypatch)
        leads = {h.thread: SEAT_B}
        if two:
            other = await opened(h, "Green")
            await rpc(h, "thread.lead.set", h.desk, thread_id=other, stream=SENDER)
            leads[other] = SENDER
        row, own = await say(h, client, "whole", text=WORDS)
        saved = await classify(h, row, own, dict(places=list(leads)))
        assert saved["pass"]["members"] == []
        await desk_answer(h, row, error="thread_lead_holds_reply")
        await pump(h)
        await pump(h)
        assert not await query(h, "SELECT 1 FROM v2_home_route_copies")
        assert set(direction(await history(client, include_thread_origins=True))["whole"]["sent_thread_ids"]) == set(leads)
        for thread, target in leads.items():
            assert h.inputs_at(target) == 1
            wire, = [text for name, text in h.tmux.inputs if name == target.split(":")[1]]
            assert ("only your part" in wire) == two
            title = (await rpc(h, "thread.show", h.desk, thread_id=thread))["title"]
            assert f'\n[Service: you lead the thread "{title}"{PRIVATE}' in wire
            source, = [event for event in await h.store.fetch_session_event_tail(target, limit=10)
                       if event["kind"] == "USER"]
            assert source["text"] == WORDS
            await native_event(h, target, "Answer from " + target, "assistant", "final-" + target)
            await ThreadLedgerFiling(h.ledger).tick()
            await pump(h)
            await pump(h)
            live = await history(client, stream_id=target)
            assert [r["text"] for r in live if r["kind"] in ("USER", "ASSIST_TEXT")] == [WORDS, "Answer from " + target]
            await rpc(h, "thread.lead.clear", h.desk, thread_id=thread)
            timeline = await client.rpc("thread_ledger.timeline", thread=thread, full=True)
            assert [r["text"] for r in reversed(timeline["entries"]) if r["subject_kind"] in
                    ("operator_message", "publication", "direct_message", "direct_reply")] == [WORDS, "Answer from " + target]
        events = await history(client, include_thread_origins=True)
        replies = [event for event in events if event.get("reply_to_message_id") == "whole"]
        assert [r["text"] for r in replies] == ["Answer from " + target for target in leads.values()]
        for event, thread in zip(replies, leads):
            origin = event["raw"]["thread_origin"]
            assert origin["handover"] is True and origin["thread_id"] == thread
            assert origin["parent"]["message_id"] == "whole"
        assert not await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")
    journey_of(tmp_path, monkeypatch, body)


def test_expiry_returns_once_and_late_answer_is_not_copied(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        install_transcript(h, monkeypatch)
        row, own = await say(h, client, "late")
        await classify(h, row, own, {"places": [h.thread]})
        await pump(h)
        await pump(h, expire=True)
        await pump(h, expire=True)
        assert h.inputs_at(SEAT_B) == 1
        returned, = await query(h, "SELECT body FROM v2_outbound_notices WHERE kind='thread_lead_return'")
        assert h.thread in returned["body"] and "timeout" in returned["body"] and "thread:" + own in returned["body"]
        assert "The lead's reason" not in returned["body"]
        part, = (await pending(h, row))["home_parts"]
        assert part["state"] == "returned" and part["thread_id"] == h.thread
        await native_event(h, SEAT_B, "Too late", "assistant", "late-final")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='late'")
    journey_of(tmp_path, monkeypatch, body)


def test_home_destination_requires_open_discussion(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "source")
        await classify(h, row, own, {"places": []})
        await desk_answer(h, row)
        row, own = await say(h, client, "new")
        for choice, why in [([own], "home_discussion_open_thread_required"),
                            (["message:source"], "home_places_invalid"),
                            (["thread:" + own], "home_places_invalid"),
                            ([h.thread, h.thread], "home_places_invalid")]:
            await classify(h, row, own, {"places": choice}, error=why)
        choice = {"places": [h.thread]}
        await classify(h, row, own, choice, error="home_discussion_lead_required")
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        await classify(h, row, own, choice)
    journey_of(tmp_path, monkeypatch, body)


def test_inline_cannot_become_tracked_work(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "inline")
        await classify(h, row, own, {"places": []})
        from test_thread_home_route import seat
        async with seat(h, SEAT_A) as desk:
            refused = await desk("assistant.publish", request_id="publish:" + row["dispatch_id"],
                               composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"],
                               reply_to_message_id="inline", publish_kind="prose", response_state="final",
                               message="More work is coming.", owes="Check the remaining cases")
        assert refused.get("error_code") == "home_work_requires_thread", refused
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='inline'")
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body)


def test_prior_home_reference_never_stands_for_a_discussion(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "earlier")
        await classify(h, row, own, {"places": []})
        await desk_answer(h, row)
        row, own = await say(h, client, "work")
        await classify(h, row, own, dict(tags=["thread:" + own, "management"], about_thread_ids=[],
            answer="leads", home_decision={"kind": "continue", "reference": "message:earlier"}),
            error="home_places_required")
        for extra in (dict(tags=["thread:" + own]), dict(inline="completed"), dict(ongoing=True), dict(ongoing="yes")):
            await classify(h, row, own, dict(places=[], **extra), error="home_places_invalid")
        await classify(h, row, own, dict(places=[], ongoing=False))
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("action", ["promise", "lane"])
def test_inline_source_is_checked_at_the_work_writer(tmp_path, monkeypatch, action):
    from test_assistant_composite_addressing import SEAT_A
    async def body(h, client):
        row, own = await say(h, client, "inline")
        await classify(h, row, own, {"places": []})
        await desk_answer(h, row)
        with pytest.raises(ValueError, match="^home_work_requires_thread$"):
            if action == "promise":
                await h.composite.owed.request("open", {"message_id": "inline", "label": "More work"}, h.desk)
            else:
                await h.store.apply_assistant_composite_operation(
                    stream_id=COMPOSITE_CHAT, operation_id="inline-action", operation="lane.admit",
                    lane_id="work-inline", actor_stream_id=SEAT_A, actor_generation=h.gen[SEAT_A],
                    dispatch_id=row["dispatch_id"], authority_stream_id=SEAT_A,
                    payload={"mode": "new", "request_message_id": "inline", "subject": "More work"})
        assert not await query(h, "SELECT 1 FROM v2_assistant_owed WHERE source_id='inline'")
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_lanes WHERE lane_id='work-inline'")
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("direct", [False, True])
def test_empty_provision_does_not_authorize_a_work_send(tmp_path, monkeypatch, direct):
    from test_assistant_composite_addressing import HOST, SEAT_A, SENDER
    from sessions import VerbError
    async def body(h, client):
        name = "empty-provision"
        await h.sessions.open(HOST, name, provider="claude", pane_status="pane_alive")
        await h.sessions.refresh()
        target = HOST + ":" + name

        def provision(conn):
            with conn:
                conn.execute("""UPDATE sessions SET commissioner_stream_id=?, commissioner_generation=?,
                    objective_source='derived', objective='New session' WHERE host=? AND session_name=?""",
                    (SEAT_A, h.gen[target], HOST, name))
                conn.execute("""INSERT INTO v2_spawn_outcomes(host,session_name,request_id,state,reason,updated_at)
                              VALUES (?,?,'empty','delivered','not_requested',?)""", (HOST, name, time.time()))
        h.gen[target] = h.sessions.get(target)["session_generation"]
        await h.store.submit(provision)

        async def send(sender, key):
            send_input = (lambda **msg: h.comms.send(msg)) if direct else h.send
            return await send_input(to_stream_id=target, request_id=key, from_stream_id=sender,
                                text="Confirm the task", msg_id=111,
                                _auth_context=h.peer(stream_id=sender, session_generation=h.gen[sender]),
                                inbox=None)
        with pytest.raises(VerbError) as refused:
            await send(SEAT_A, "work")
        assert refused.value.code in {"home_work_requires_thread", "work_assignment_required"} and h.inputs_at(target) == 0
        assert (await send(SENDER, "unrelated"))["submission_confirmed"]
    journey_of(tmp_path, monkeypatch, body)


def test_handover_restart(tmp_path, monkeypatch):
    from store import Store
    import test_send_semantics
    from test_thread_overlap import restart

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "reopen.db")))

    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        install_transcript(h, monkeypatch)
        row, own = await say(h, client, "survive")
        await classify(h, row, own, {"places": [h.thread]})
        await pump(h)
        assert h.inputs_at(SEAT_B) == 1
        h.composite.thread_ledger, filing = await restart(h, h.ledger)
        await pump(h)
        assert h.inputs_at(SEAT_B) == 1
        await native_event(h, SEAT_B, "Still here.", "assistant", "after-restart")
        await filing.tick()
        await pump(h)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await pump(h)
        assert h.inputs_at(SEAT_B) == 1
        assert len(await query(h, """SELECT 1 FROM v2_assistant_composite_publications
                                     WHERE reply_to_message_id='survive'""")) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("primary,both_installed,override,denied,expected", [
    ("claude", False, None, False, "codex"),
    ("codex", True, None, False, "codex"),
    ("claude", True, None, False, "claude"),
    ("codex", True, "claude/claude-fable-5-2/high", False, "claude"),
    ("codex", True, None, True, "codex"),
])
def test_single_provider_and_upgrade(tmp_path, monkeypatch, primary, both_installed, override, denied, expected):
    import shutil
    from types import SimpleNamespace
    import machines
    from test_home_idea_chat import planner
    from test_thread_home_route import thread_tags
    from test_thread_home_route import seat, SEAT_A

    async def body(h, client):
        h.planner_provider = expected
        pane = planner(h, tmp_path, monkeypatch)
        row, own = await say(h, client, "new", text="Suggest a separate panel")
        def setup(conn):
            with conn:
                conn.execute("DELETE FROM kv WHERE k=?", (thread_tags.PLANNER,))
                conn.execute("UPDATE sessions SET provider=? WHERE host=? AND session_name=?",
                             (primary, *SEAT_A.split(":", 1)))
                if override:
                    thread_tags.set_setting(conn, thread_tags.PLANNER, override)
        await h.store.submit(setup)
        attempts = []
        if denied:
            async def unavailable(ledger, choices, *_):
                attempts.append(choices["provider"])
                raise ValueError("fixture_unavailable")
            monkeypatch.setattr("thread_chat.launch", unavailable)
        with monkeypatch.context() as scope:
            binary = shutil.which
            launcher = "installed-claude" if both_installed else "missing-claude"
            scope.setattr(machines, "load_machines", lambda: [
                SimpleNamespace(is_local=True, claude_bin=launcher, codex_bin="only-codex")])
            scope.setattr(shutil, "which", lambda name, *a, **kw:
                          "/mock/" + name if name in {"only-codex", "installed-claude"} else binary(name, *a, **kw))
            choice = {"places": [{"new": "Panels"}]}
            await classify(h, row, own, choice)
            await pump(h)
            await pump(h)
            async with seat(h, SEAT_A) as desk:
                result = await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT,
                                    dispatch_id=row["dispatch_id"], request_id="classify:" + row["dispatch_id"],
                                    inputs={"new": choice})
                assert result["status"] == "replayed"
        item, = await query(h, "SELECT * FROM v2_home_discussions WHERE input_id='new'")
        assert json.loads(item["selection_json"])["planner"].split("/")[0] == expected
        if denied:
            assert attempts == [expected] and not item["receipt_id"] and pane.created == 0
            part, = (await pending(h, row))["home_parts"]
            assert part["state"] == "returned"
            assert len(await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")) == 1
            return
        assert item["thread_id"] and item["receipt_id"]
        assert h.inputs_at(item["target"]) == pane.created == 1
        wire, = [text for name, text in h.tmux.inputs if name == item["target"].split(":")[1]]
        assert wire.endswith('\n[Service: you lead the thread "Panels"' + PRIVATE)
        source, = [event for event in await h.store.fetch_session_event_tail(item["target"], limit=10) if event["kind"] == "USER"]
        assert source["text"] == "Suggest a separate panel"
        await native_event(h, item["target"], "Panel details", "assistant", "panel-answer")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        await switch(h, "off")
        await pump(h)
        assert h.inputs_at(item["target"]) == 1
        assert len(await query(h, """SELECT 1 FROM v2_assistant_composite_publications
                                     WHERE reply_to_message_id='new'""")) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_joint_native_answer_stays_private(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        install_transcript(h, monkeypatch)
        for key in ("first", "second"):
            row, own = await say(h, client, key, text=key)
            await classify(h, row, own, {"places": [h.thread]})
            await pump(h)
        await native_event(h, SEAT_B, "Combined answer", "assistant", "joint")
        await ThreadLedgerFiling(h.ledger).tick()
        assert len(await query(h, "SELECT 1 FROM v2_thread_native_members")) == 2
        await pump(h)
        assert not await query(h, "SELECT 1 FROM v2_assistant_composite_publications")
    journey_of(tmp_path, monkeypatch, body)


def test_origin_updates_name_only_changed_rows(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        install_transcript(h, monkeypatch)
        row, own = await say(h, client, "notify")
        await classify(h, row, own, {"places": [h.thread]})
        frames = []
        broadcast = h.composite.broadcast

        async def capture(frame):
            if frame["type"] == "assistant.thread_origins.changed":
                frames.append(frame)
            if broadcast:
                await broadcast(frame)

        monkeypatch.setattr(h.composite, "broadcast", capture)
        await pump(h)
        await pump(h)
        notice = {"type": "assistant.thread_origins.changed", "stream_id": COMPOSITE_CHAT}
        assert frames == [dict(notice, affected_seqs=[row["event_id"]])]
        frames.clear()
        await native_event(h, SEAT_B, "The answer.", "assistant", "linked")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        await pump(h)
        reply, = await query(h, "SELECT event_id FROM v2_assistant_composite_publications WHERE reply_to_message_id='notify'")
        assert frames == [dict(notice, affected_seqs=[reply["event_id"]])]
    journey_of(tmp_path, monkeypatch, body)


def test_only_the_returned_source_can_skip_places(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        install_transcript(h, monkeypatch)
        row, own = await say(h, client, "unanswered")
        await classify(h, row, own, {"places": [h.thread]})
        await pump(h)
        await pump(h, expire=True)
        view = await pending(h, row)
        assert view["returned_inputs"] == ["unanswered"]
        await classify(h, row, own, {"places": [{"new": "Second try"}]},
                       request="returned", error="home_places_conflict")
        await classify(h, row, own, {}, request="returned")
        await desk_answer(h, row)
        row, own = await say(h, client, "fresh")
        await classify(h, row, own, {}, error="home_places_required")
        assert h.inputs_at(SEAT_B) == 1
        assert not await query(h, "SELECT 1 FROM v2_home_discussions")
    journey_of(tmp_path, monkeypatch, body)


def test_direct_reply_keeps_its_destination_without_an_old_copy(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        install_transcript(h, monkeypatch)
        row, own = await say(h, client, "one")
        await classify(h, row, own, {"places": [h.thread]})
        await pump(h)
        await native_event(h, SEAT_B, "Blue.", "assistant", "first-final")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        event, = [e for e in await history(client, include_thread_origins=True) if e.get("reply_to_message_id") == "one"]
        row, own = await say(h, client, "follow", text="How dark?", reply_to_message_id=event["message_id"])
        assert not await query(h, "SELECT 1 FROM v2_home_route_copies")
        assert (await pending(h, row))["fixed_places"] == {"follow": [h.thread]}
        await classify(h, row, own, {"places": []}, error="home_places_conflict")
        await classify(h, row, own, {"places": [h.thread]})
        await pump(h)
        assert h.inputs_at(SEAT_B) == 2
    journey_of(tmp_path, monkeypatch, body)


def test_old_pending_duty_survives_upgrade_and_exact_retry(tmp_path, monkeypatch):
    from store import Store
    import test_send_semantics
    from test_thread_overlap import restart
    from test_thread_home_route import mark, reply, seat

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "legacy.db")))

    async def body(h, client):
        row, own = await say(h, client, "old")
        choice = mark(h.thread)
        # A committed pre-upgrade duty and its classification survive the process.
        with monkeypatch.context() as old:
            old.setattr("thread_home_route.native_mode", lambda c: False)
            prior = await classify(h, row, own, choice)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        async with seat(h, SEAT_A) as desk:
            result = await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT,
                dispatch_id=row["dispatch_id"], request_id="classify:" + row["dispatch_id"],
                inputs={"old": {"tags": ["thread:" + own], **choice}})
        assert result["status"] == "replayed" and result["receipt"] == prior["receipt"]
        await classify(h, row, own, {"places": [h.thread]}, error="assistant_classify_conflict")
        await pump(h)
        assert len(await query(h, "SELECT 1 FROM v2_home_route_copies")) == 1
        await reply(h, "final", key="old")
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='old'")) == 1
        row, own = await say(h, client, "new")
        await classify(h, row, own, choice, error="home_places_required")
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("literal", [False, True])
def test_replayed_native_wire_keeps_hint_out_of_user_text(tmp_path, monkeypatch, literal):
    from claude_jsonl_norm import normalize_claude_jsonl_record
    import thread_tags
    from test_assistant_composite_addressing import HOST

    async def body(h, client):
        from message_envelopes import HOME_HINT
        words = WORDS + (HOME_HINT if literal else "")
        other = await opened(h, "Green")
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        await rpc(h, "thread.lead.set", h.desk, thread_id=other, stream=SENDER)
        install_transcript(h, monkeypatch)
        row, own = await say(h, client, "unstamped", text=words)
        await classify(h, row, own, {"places": [h.thread, other]})
        await pump(h)
        name = SEAT_B.split(":")[1]
        wire, = [text for pane, text in h.tmux.inputs if pane == name]
        assert "only your part" in wire
        # A later equal occurrence cannot borrow the winning stamp.
        event, = normalize_claude_jsonl_record({
            "type": "user", "sessionId": "native-" + name, "uuid": "later", "timestamp": thread_tags.timestamp(),
            "message": {"role": "user", "content": [{"type": "text", "text": wire}]}},
            host=HOST, session_name=name)
        shown = await h.store.stamp_event_with_send_receipt(event)
        assert shown.get("receipt_id") is None
        assert shown["text"] == words
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("state", ["private", "finished"])
def test_unavailable_destination_cannot_claim_input(tmp_path, monkeypatch, state):
    async def body(h, client):
        if state == "private":
            def restrict(conn):
                with conn:
                    conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                                 (h.thread, "private", "operator:foreign", "fixture", "{}"))
            await h.store.submit(restrict)
        else:
            await rpc(h, "thread.finish", thread_id=h.thread)
        row, own = await say(h, client, "restricted")
        code = "assistant_about_target_unavailable" if state == "private" else "home_discussion_open_thread_required"
        await classify(h, row, own, {"places": [h.thread]}, error=code)
        assert not await query(h, "SELECT * FROM v2_home_route_marks WHERE message_id='restricted'")
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("delivered", [False, True])
@pytest.mark.parametrize("case", ["input", "dispatch", "strict-off", "archive"])
def test_promise_on_a_note_checks_its_original_home_reference(tmp_path, monkeypatch, delivered, case):
    from test_thread_home_route import seat, STRICT
    if case == "archive":
        import test_send_semantics
        from store import Store
        monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "paired.db")))

    async def body(h, client):
        if delivered:
            await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
            install_transcript(h, monkeypatch)
        row, own = await say(h, client, "inline-note")
        await classify(h, row, own, {"places": [h.thread] if delivered else []})
        if delivered:
            await pump(h)
            assert h.inputs_at(SEAT_B) == 1
        else:
            await desk_answer(h, row)
        if case == "strict-off":
            await h.store.put(STRICT, "off")
        ref = "message:" + ("inline-note" if case == "input" else row["dispatch_id"])
        async with seat(h, SEAT_A) as desk:
            publication = await desk("assistant.publish", request_id="note", composite_stream_id=COMPOSITE_CHAT,
                publish_kind="prose", message="Separate update", tags=["thread:" + own],
                note_type="problem", ref=ref)
            assert publication.get("event_id"), publication
        if case == "archive":
            # Synthetic older pair. Current retention keeps standing operator authority hot.
            import retention
            from datetime import datetime, timezone
            from test_receipt_route_retention import move
            future = datetime(2100, 1, 1, tzinfo=timezone.utc)
            with monkeypatch.context() as old:
                old.setattr(retention, "_settled_route", lambda c, r, cutoff: r["input_identity"] == "inline-note")
                old.setattr(retention, "_settled_receipt", lambda c, r, cutoff: r["to_stream_id"] == COMPOSITE_CHAT)
                assert (await move(h.store, retention.ROUTE_TABLE, cutoff=future))["moved"] == 1
                assert (await move(h.store, cutoff=future))["moved"] == 1
        args = {"publication_key": "note", "label": "More work"}
        if delivered:
            first = await h.composite.owed.request("open", args, h.desk)
            retry = await h.composite.owed.request("open", args, h.desk)
            assert first["item"]["owed_id"] == retry["item"]["owed_id"]
            assert len(await query(h, "SELECT 1 FROM v2_assistant_owed WHERE source_id='note'")) == 1
            return
        with pytest.raises(ValueError, match="^home_work_requires_thread$"):
            await h.composite.owed.request("open", args, h.desk)
        assert not await query(h, "SELECT 1 FROM v2_assistant_owed WHERE source_id='note'")
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("dispatch", [False, True])
def test_result_promise_after_confirmed_delivery(tmp_path, monkeypatch, dispatch):
    from test_thread_home_route import seat
    monkeypatch.delenv("PENTACLE_THREAD_PROMISES_ENABLED", raising=False)

    async def body(h, client):
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "real-source")
        await classify(h, row, own, {"places": [h.thread]})
        await pump(h)
        assert h.inputs_at(SEAT_B) == 1
        await native_event(h, SEAT_B, "Done here", "assistant", "answered")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        async with seat(h, SEAT_A) as desk:
            preview = await desk("assistant.owed.reconcile", home_thread_id=own)
            await desk("assistant.owed.reconcile", home_thread_id=own, apply_digest=preview["digest"])
            monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", "1")
            opening = dict(request_id="delivery-note", composite_stream_id=COMPOSITE_CHAT,
                           publish_kind="prose", note_type="result", tags=["thread:" + own],
                           ref="message:" + (row["dispatch_id"] if dispatch else "real-source"),
                           message="I will post a link.", owes="Send link", owes_due="+1h")
            first = await desk("assistant.publish", **opening)
            assert first.get("owed_id"), first
            retry = await desk("assistant.publish", **opening)
            assert retry["duplicate"] and retry["owed_id"] == first["owed_id"]
            import thread_promise_notices
            oid = first["owed_id"]
            owner = h.composite.owed
            def due(conn):
                with conn:
                    thread_promise_notices.due(conn, COMPOSITE_CHAT, owner.binding(conn),
                                               first["next_check_in"], h.store, owner)
            await h.store.submit(due)
            await h.store.submit(due)
            assert len(await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='owed_due'")) == 1
            base = dict(composite_stream_id=COMPOSITE_CHAT, publish_kind="prose", note_type="result",
                        tags=["thread:" + own], ref="owed:" + oid)
            for change in (dict(request_id="later", updates=oid, expected_revision=1,
                                message="More time", owes_due="+3h"),
                           dict(request_id="finished", closes=[oid], expected_revision=2, message="Here it is")):
                saved = await desk("assistant.publish", **base, **change)
                assert saved.get("event_id"), saved
                again = await desk("assistant.publish", **base, **change)
                assert again["duplicate"] and again["event_id"] == saved["event_id"]
            assert saved["closed_owed_ids"] == [oid]
        assert await query(h, "SELECT owed_id,state FROM v2_assistant_owed WHERE opened_by='delivery-note'") == [
            {"owed_id": oid, "state": "closed"}]
    journey_of(tmp_path, monkeypatch, body)


def test_photo_only_two_answers_share_the_exact_parent(tmp_path, monkeypatch):
    import test_send_semantics
    import thread_labels

    async def body(h, client):
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        second = await opened(h, "Green")
        await rpc(h, "thread.lead.set", h.desk, thread_id=second, stream=SENDER)
        photo = {"key": test_send_semantics.SHA, "mime": "image/png"}
        row, own = await say(h, client, "photo", text="", attachments=[photo])
        await classify(h, row, own, {"places": [h.thread, second]})
        await pump(h)
        for i, target in enumerate((SEAT_B, SENDER)):
            assert h.inputs_at(target) == 1
            await native_event(h, target, "Photo answer " + str(i), "assistant", "photo-" + str(i))
            await ThreadLedgerFiling(h.ledger).tick()
            await pump(h)
        events = await history(client, include_thread_origins=True)
        parent, = [e for e in events if e.get("message_id") == "photo"]
        assert parent["text"] == "" and parent["attachments"] == [photo]
        assert parent["raw"]["thread_origin"]["sent_thread_ids"] == [h.thread, second]
        answers = [e for e in events if e.get("reply_to_message_id") == "photo"]
        assert len(answers) == 2
        for event, target in zip(answers, (h.thread, second)):
            origin = event["raw"]["thread_origin"]
            assert origin["handover"] and origin["thread_id"] == target
            assert origin["parent"] == dict(stream_id=COMPOSITE_CHAT, message_id="photo", daemon_seq=row["event_id"])
            label = await h.store.submit(lambda c: thread_labels._origin(c, COMPOSITE_CHAT, event["daemon_seq"]))
            assert label["thread_origin"]["parent"] == origin["parent"]
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("case", ["late-first", "one-day", "never-sent", "lost-lead"])
def test_delivery_deadline_is_not_the_native_answer_deadline(tmp_path, monkeypatch, case):
    from datetime import timedelta
    from home_handover import drain
    import thread_tags as tags

    async def body(h, client):
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "timed")
        await classify(h, row, own, {"places": [h.thread]})
        mark, = await query(h, "SELECT decided_at FROM v2_home_route_marks WHERE message_id='timed'")
        decision = tags.instant(mark["decided_at"]).timestamp()
        if case != "never-sent":
            await pump(h)
            assert h.inputs_at(SEAT_B) == 1
        if case == "lost-lead":
            await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
        await drain(h.ledger, now=decision + (1 if case == "lost-lead" else 300))
        part, = (await pending(h, row))["home_parts"]
        if case in ("never-sent", "lost-lead"):
            assert part["state"] == "returned"
            assert h.inputs_at(SEAT_B) == int(case == "lost-lead")
            return
        assert part["state"] == "landed"
        receipt, = await query(h, """SELECT created_at FROM v2_send_receipts
            WHERE request_id=? AND state='landed' AND submission_confirmed=1 ORDER BY rowid LIMIT 1""", part["request_id"])
        landed = tags.instant(receipt["created_at"])
        if case == "one-day":
            await drain(h.ledger, now=landed.timestamp() + 86399)
            assert (await pending(h, row))["home_parts"][0]["state"] == "landed"
            await drain(h.ledger, now=landed.timestamp() + 86401)
            assert (await pending(h, row))["home_parts"][0]["state"] == "returned"
            return
        with monkeypatch.context() as future:
            stamp = tags.timestamp
            at = landed + timedelta(seconds=300.454)
            future.setattr(tags, "timestamp", lambda t=None: stamp(t or at))
            await native_event(h, SEAT_B, "First verified answer", "assistant", "first-timed")
        await ThreadLedgerFiling(h.ledger).tick()
        await drain(h.ledger, now=at.timestamp() + 1)
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='timed'")) == 1
        assert not await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")
    journey_of(tmp_path, monkeypatch, body)


def test_expiry_uses_native_filing_timestamp(tmp_path, monkeypatch):
    """A late proof is filed at claim time, before its confirming receipt."""
    from datetime import timedelta
    import home_handover
    import thread_tags as tags

    async def body(h, client):
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "timed")
        await classify(h, row, own, {"places": [h.thread]})
        await pump(h)
        await ThreadLedgerFiling(h.ledger).tick()
        part, = (await pending(h, row))["home_parts"]
        claim = tags.instant(tags.timestamp()) - timedelta(seconds=60)
        def earlier(conn):
            with conn:
                assert conn.execute("""UPDATE v2_thread_filing_state SET happened_at=?
                    WHERE source='reply' AND subject_id=?""", (tags.timestamp(claim), part["request_id"])).rowcount == 1
        await h.store.submit(earlier)
        await home_handover.drain(h.ledger, now=claim.timestamp() + 86400)
        assert (await pending(h, row))["home_parts"][0]["state"] == "returned"
    journey_of(tmp_path, monkeypatch, body)
