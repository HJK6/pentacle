"""Only the bound desk can record the operator's ordinary filed-thread cleanup."""
import pytest

import thread_tags as tags
from test_assistant_owed import ROOT, UNFILED, auth, owed, reply
from test_thread_brief import LANE
from test_thread_filing import run_with_questions, seed_question
from test_thread_organization import lanes
from test_thread_publish_tags import run
from store_routing import pending_input
from test_thread_registry import OPERATOR, command, configure, tag, timeline
from thread_items import items


async def setup(h):
    await configure(h)
    await h.store.submit(lanes)
    await h.ledger.request("setting.set", {"name": tags.APPEND_V2, "value": "on"}, OPERATOR)
    approval = await h.route("operator-approval")
    await h.composite.publish(reply(h, approval, **UNFILED), actor_stream_id=ROOT)
    tid = (await command(h, "open", caller=auth(h), title="Filed"))["thread_id"]
    await command(h, "file", tid, caller=auth(h), home_lane=LANE, expected_filing=0)
    return tid


async def request(h, tid, key="archive"):
    return dict(request_id=key, expected_revision=(await command(h, "show", tid))["revision"],
                reason="Operator cleanup", ruling_message_id="operator-approval")


def test_off_desk_cleanup_is_revision_bound_and_preserves_open_promise(tmp_path):
    async def body(h):
        tid = await setup(h)
        desk = auth(h)
        route = await h.route("request-a")
        await tag(h, "request-a", tid)
        result = await h.composite.publish(reply(h, route, owes="relay", **UNFILED), actor_stream_id=ROOT)
        key = result["owed_id"]
        args = dict(await request(h, tid), due_at="2099-01-01T00:00:00Z")
        for _ in range(2):
            parked = await command(h, "park", tid, caller=desk, **args)
            assert parked["state"] == "parked" and parked["open_owed_ids"] == [key]
            assert parked["return"]["due_at"].startswith("2099-01-01T00:00:00")
        assert [item["detail"] for item in await timeline(h, tid)].count("parked") == 1
        with pytest.raises(ValueError, match="thread_request_conflict"):
            await command(h, "park", tid, caller=desk, **dict(args, ruling_message_id="request-a"))
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            old = dict(await request(h, tid, "stale"), expected_revision=args["expected_revision"])
            await command(h, "reopen", tid, caller=desk, **old)
        for action, state in (("reopen", "open"), ("finish", "finished")):
            after = await command(h, action, tid, caller=desk, **await request(h, tid, action))
            assert after["state"] == state and after["open_owed_ids"] == [key]
        assert (await owed(h, "show", owed_id=key))["item"]["state"] == "open"
        assert (await h.ledger.request("setting.get", {"name": tags.EVOLUTION}, OPERATOR))["value"] == "off"
    run(tmp_path, body)


def test_off_desk_cleanup_requires_exact_scope(tmp_path):
    async def body(h):
        tid = await setup(h)
        desk = auth(h)
        args = await request(h, tid)
        before = await timeline(h, tid)
        for who, action, updates in [
            (desk, "retire", {}), (desk, "defer", {}),
            (desk, "merge", {}), (desk, "merge.undo", {}), (desk, "park", {}),
            (desk, "finish", dict(ruling_message_id="unknown")),
            (desk, "finish", dict(expected_revision="old")),
        ]:
            with pytest.raises(ValueError):
                await command(h, action, tid, caller=who, **(args | updates))
        assert await timeline(h, tid) == before
        # A thread without a home lane needs none to be finished.
        other = (await command(h, "open", caller=desk, title="Unfiled"))["thread_id"]
        assert (await command(h, "finish", other, caller=desk, **await request(h, other)))["state"] == "finished"
    run(tmp_path, body)


def test_the_desk_reopens_a_finished_thread_without_a_home_lane(tmp_path):
    async def body(h):
        await setup(h)
        desk = auth(h)
        tid = (await command(h, "open", caller=desk, title="Unfiled"))["thread_id"]
        await command(h, "finish", tid, caller=desk, **await request(h, tid))
        args = await request(h, tid, "reopen")
        before = await timeline(h, tid)
        for who, action, updates in [
            (desk, "reopen", dict(ruling_message_id="unknown")), (desk, "reopen", dict(ruling_message_id="")),
            (desk, "reopen", dict(expected_revision="old")), (OPERATOR, "reopen", {}),
            (desk, "park", dict(due_at="2099-01-01T00:00:00Z")),
        ]:
            with pytest.raises(ValueError):
                await command(h, action, tid, caller=who, **(args | updates))
        with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
            await command(h, "reopen", tid, caller=desk, **{k: v for k, v in args.items() if k != "ruling_message_id"})
        assert await timeline(h, tid) == before
        reopened = await command(h, "reopen", tid, caller=desk, **args)
        assert reopened["state"] == "open"
        assert (await command(h, "reopen", tid, caller=desk, **args))["revision"] == reopened["revision"]
        # Parking still needs the lane that the thread returns to.
        with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
            await command(h, "park", tid, caller=desk, due_at="2099-01-01T00:00:00Z", **await request(h, tid, "park"))
    run(tmp_path, body)


@pytest.mark.parametrize("blocker", ["open_card", "unanswered"])
def test_off_desk_cleanup_protects_work(tmp_path, blocker):
    async def body(h, db):
        tid = await setup(h)
        if blocker == "open_card":
            seed_question(db, "q-protected")
            await h.ledger.request("tag.add", {"subject": "question:q-protected", "tag": "thread:" + tid}, OPERATOR)
        else:
            await h.route("no-final")
            await tag(h, "no-final", tid)
        before = await timeline(h, tid)
        with pytest.raises(ValueError, match="thread_question_pending|thread_pending_reply"):
            await command(h, "park", tid, caller=auth(h), due_at="2099-01-01T00:00:00Z", **await request(h, tid))
        assert await timeline(h, tid) == before
        assert (await command(h, "finish", tid, caller=auth(h), **await request(h, tid)))["state"] == "finished"
        # A message of the main chat that nobody handed over was the desk's all along.
        assert set(await items(h)) == ({"question"} if blocker == "open_card" else set())
        if blocker == "unanswered":
            assert "no-final" in await h.store.read_feature(lambda conn: [row[0] for row in conn.execute(
                "SELECT input_identity FROM v2_assistant_composite_routes r WHERE " + pending_input())])
    run_with_questions(tmp_path, body)


def test_publication_only_promise_and_due_return(tmp_path):
    from test_assistant_owed import note
    from test_thread_record import rpc
    import thread_lifecycle

    async def body(h):
        tid = await setup(h)
        await h.ledger.request("setting.set", {"name": tags.LEGACY_CUTOFF, "value": "on"}, OPERATOR)
        message = note(h, "relay-note", ref="message:operator-approval", tags=["thread:" + tid], owes="mock decision")
        result = await h.composite.publish(message, actor_stream_id=ROOT)
        key = result["owed_id"]
        async def inspect():
            return (await owed(h, "show", owed_id=key))["item"]
        original = await inspect()
        assert original["source_kind"] == "publication" and not original["source_ids"]
        parked = await rpc(h, "thread.park", auth(h), thread_id=tid, due_at="2099-01-01T00:00:00Z",
                           **await request(h, tid))
        assert parked["open_owed_ids"] == [key]
        assert (await inspect()) == original
        def tick(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return thread_lifecycle.due(conn, h.ledger.composite_stream, now="2099-01-02T00:00:00Z")
        assert len(await h.ledger.write(tick)) == 1
        assert await h.ledger.write(tick) == []
        assert (await inspect()) == original
        assert (await command(h, "show", tid))["state"] == "open"
    run(tmp_path, body)


@pytest.mark.parametrize("mode", ["home", "private", "standing", "old_generation"])
def test_protected_destinations_and_authority_cannot_use_cleanup(tmp_path, mode):
    from test_assistant_owed import ASSISTANT
    async def body(h):
        tid = await setup(h)
        args = await request(h, tid)
        desk = auth(h)
        def change(conn):
            with conn:
                if mode == "home":
                    conn.execute("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,1)",
                                 (ASSISTANT, tid))
                if mode == "private":
                    conn.execute("""INSERT INTO v2_thread_direct_starts
                        (thread_id,request_id,operator,intent_digest,launch_json)
                        VALUES (?,'direct','operator:private','digest','{}')""", (tid,))
        await h.store.submit(change)
        if mode == "standing":
            h.ledger.public_append_standing_checker = lambda conn, identity: identity == tid
        if mode == "old_generation":
            desk = dict(desk, session_generation="superseded")
        with pytest.raises(ValueError):
            await command(h, "finish", tid, caller=desk, **args)
        assert await h.store.submit(lambda conn: not conn.execute(
            "SELECT 1 FROM v2_thread_events WHERE operation='finished'").fetchone())
    run(tmp_path, body)


@pytest.mark.parametrize("source", ["operator", "publication", "seat", "unknown", "closed", "unlinked", "untrusted"])
def test_only_proven_operator_input_in_this_open_home_is_direct_evidence(tmp_path, source):
    from test_assistant_owed import note
    from test_thread_filing import insert_receipt

    async def body(h):
        tid = await setup(h)
        desk = auth(h)
        reference = "send-decision"
        origin = (await command(h, "open", caller=desk, title="Review"))["thread_id"]
        if source == "publication":
            message = note(h, reference, ref="message:operator-approval", tags=["thread:" + origin])
            await h.composite.publish(message, actor_stream_id=ROOT)
            reference = (await timeline(h, origin))[0]["subject_id"]
        elif source != "unknown":
            def seed(conn):
                with conn:
                    insert_receipt(conn, 101, request=reference, trusted=int(source != "untrusted"))
                    if source == "seat":
                        conn.execute("UPDATE v2_send_receipts SET actor_stream_id=? WHERE request_id=?",
                                     (ROOT, reference))
            await h.store.submit(seed)
            if source in {"operator", "closed"}:
                await h.ledger.request("tag.add", {"subject": "direct_message:" + reference,
                                                   "tag": "thread:" + origin}, OPERATOR)
                if source == "closed":
                    await command(h, "finish", origin)
        args = dict(await request(h, tid), ruling_message_id=reference)
        if source == "operator":
            result = await command(h, "finish", tid, caller=desk, **args)
            assert result["state"] == "finished"
            assert (await command(h, "finish", tid, caller=desk, **args))["revision"] == result["revision"]
        else:
            with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
                await command(h, "finish", tid, caller=desk, **args)
    run(tmp_path, body)


def test_held_lead_duty_prevents_parking(tmp_path):
    from test_assistant_owed import ASSISTANT
    from test_thread_leads import seat
    from test_thread_replies import DELIVERY, ENFORCE, MODE, require_tags, setting

    async def body(h):
        tid = await setup(h)
        await require_tags(h)
        await setting(h, ENFORCE, "on")
        await setting(h, DELIVERY, "on")
        await setting(h, MODE, "reply")
        lead = await seat(h)
        await command(h, "lead.set", tid, caller=auth(h), stream=lead["stream_id"])
        incoming = await h.route("held-input")
        dispatch = incoming["dispatch_id"]
        response = await h.composite.classify(dict(dispatch_id=dispatch, request_id="classify:" + dispatch,
            _auth_context=auth(h), inputs={"held-input": {"tags": ["thread:" + tid]}}), actor_stream_id=ROOT)
        assert response.get("delegated"), response
        before = await command(h, "show", tid)
        assert before["held"] and before["stream_id"] == ASSISTANT
        with pytest.raises(ValueError, match="thread_pending_reply"):
            await command(h, "park", tid, caller=auth(h), due_at="2099-01-01T00:00:00Z", **await request(h, tid))
        assert (await command(h, "show", tid))["revision"] == before["revision"]
    run(tmp_path, body)


@pytest.mark.parametrize("action", ["finish", "park"])
def test_exact_retry_when_desk_action_closed_its_own_ruling_source(tmp_path, action):
    from test_thread_filing import insert_receipt

    async def body(h):
        tid = await setup(h)
        desk = auth(h)
        reference = "same-thread-ruling"

        def seed(conn):
            with conn:
                insert_receipt(conn, 101, request=reference)

        await h.store.submit(seed)
        await h.ledger.request("tag.add", {"subject": "direct_message:" + reference,
                                          "tag": "thread:" + tid}, OPERATOR)
        args = dict(await request(h, tid), ruling_message_id=reference)
        if action == "park":
            args["due_at"] = "2099-01-01T00:00:00Z"
        before = await timeline(h, tid)
        first = await command(h, action, tid, caller=desk, **args)
        assert first["state"] == ("parked" if action == "park" else "finished")
        retry = await command(h, action, tid, caller=desk, **args)
        assert retry["revision"] == first["revision"]
        with pytest.raises(ValueError, match="thread_request_conflict"):
            await command(h, action, tid, caller=desk, **dict(args, reason="Changed"))
        with pytest.raises(ValueError, match="thread_revision_conflict" if action == "finish" else "thread_cleanup_unauthorized"):
            await command(h, action, tid, caller=desk, **dict(args, request_id="another"))
        assert len(await timeline(h, tid)) == len(before) + 1

    run(tmp_path, body)


async def cleanup_pair(h, *, missing_target_origin=True, missing_picker_origin=True, link_to=None):
    """Operator opens have no desk public origin. File before switching to cleanup mode."""
    from test_thread_filing import insert_receipt

    await configure(h)
    await h.store.submit(lanes)
    desk = auth(h)
    target_actor = OPERATOR if missing_target_origin else desk
    target = (await command(h, "open", caller=target_actor, title="Filed"))["thread_id"]
    await command(h, "file", target, caller=desk, home_lane=LANE, expected_filing=0)
    picker_actor = OPERATOR if missing_picker_origin else desk
    picker = (await command(h, "open", caller=picker_actor, title="Picker"))["thread_id"]
    if link_to:
        source = (await command(h, "open", title="Linked source"))["thread_id"]
        survivor = target if link_to == "target" else picker
        plan = await command(h, "merge.preview", source, survivor_id=survivor)
        await command(h, "merge", source, request_id="link", reason="Duplicate", survivor_id=survivor,
                      expected_revision=plan["expected_revision"],
                      expected_survivor_revision=plan["expected_survivor_revision"])

    def seed(conn):
        with conn:
            insert_receipt(conn, 101, request="send-cleanup")
    await h.store.submit(seed)
    await h.ledger.request("tag.add", {"subject": "direct_message:send-cleanup", "tag": "thread:" + picker}, OPERATOR)
    await h.ledger.request("setting.set", {"name": tags.EVOLUTION, "value": "off"}, OPERATOR)
    await h.ledger.request("setting.set", {"name": tags.APPEND_V2, "value": "on"}, OPERATOR)
    return target, picker


async def check_missing_opening(h, tid):
    # A checked desk finish needs opening proof. Legacy cleanup still grants no right to append.
    args = dict(await request(h, tid, "checked"), ruling_message_id="send-cleanup")
    with pytest.raises(ValueError, match="^thread_public_append_unauthorized$"):
        await command(h, "finish", tid, caller=auth(h), **args)
    assert (await command(h, "show", tid))["revision"] == args["expected_revision"]
    await h.store.put(tags.CLOSE_CHECK, "off")


@pytest.mark.parametrize("missing_target_origin,missing_picker_origin",
                         [(True, False), (False, True), (True, True), (False, False)])
@pytest.mark.retired_evolution_path
def test_cleanup_does_not_require_or_confer_public_append(tmp_path, missing_target_origin, missing_picker_origin):
    import thread_public_append
    from test_thread_direct import OPERATOR as sender

    async def body(h):
        tid, picker = await cleanup_pair(h, missing_target_origin=missing_target_origin,
                                         missing_picker_origin=missing_picker_origin)

        def origins(conn):
            return {row["thread_id"]: tuple(row) for row in conn.execute("SELECT * FROM v2_thread_public_origins")}

        before = await h.store.submit(origins)
        assert (tid not in before) == missing_target_origin
        assert (picker not in before) == missing_picker_origin
        if missing_target_origin:
            await check_missing_opening(h, tid)
        transitions = [("finish", "finished"), ("reopen", "open"), ("park", "parked"), ("reopen", "open")]
        for index, (action, state) in enumerate(transitions):
            args = dict(await request(h, tid, f"cleanup-{index}"), ruling_message_id="send-cleanup")
            if action == "park":
                args["due_at"] = "2099-01-01T00:00:00Z"
            result = await command(h, action, tid, caller=auth(h), **args)
            assert result["state"] == state
            retry = await command(h, action, tid, caller=auth(h), **args)
            assert retry["revision"] == result["revision"]
            with pytest.raises(ValueError, match="thread_request_conflict"):
                await command(h, action, tid, caller=auth(h), **dict(args, reason="Different"))

        assert await h.store.submit(origins) == before
        for key in (tid, picker):
            if key not in before:
                send = dict(thread_id=key, request_id="append-check", input="A follow-up")
                with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
                    await h.store.submit(lambda conn: thread_public_append.reserve(conn, h.ledger, send, sender))

    run(tmp_path, body)


@pytest.mark.parametrize("linked_to", ["target", "picker"])
@pytest.mark.parametrize("guard,error", [
    ("ordinary", None),
    ("home", "thread_not_found"),
    ("private", "thread_public_append_unauthorized"),
    ("standing", "thread_public_append_unauthorized"),
    ("unknown", "thread_public_append_audience_unavailable"),
    ("foreign", "thread_public_append_unauthorized"),
    ("duplicate_open", "thread_public_append_unauthorized"),
])
@pytest.mark.retired_evolution_path
def test_cleanup_checks_every_linked_source(tmp_path, linked_to, guard, error):
    import thread_registry
    from test_assistant_owed import ASSISTANT

    async def body(h):
        tid, picker = await cleanup_pair(h, link_to=linked_to)
        survivor = tid if linked_to == "target" else picker
        _, source = await h.store.submit(lambda conn: thread_registry.thread_source_ids(conn, survivor))

        def protect(conn):
            with conn:
                if guard == "home":
                    conn.execute("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,1)",
                                 (ASSISTANT, source))
                if guard == "private":
                    conn.execute("""INSERT INTO v2_thread_direct_starts
                        (thread_id,request_id,operator,intent_digest,launch_json)
                        VALUES (?,'direct','operator:private','digest','{}')""", (source,))
                if guard == "foreign":
                    conn.execute("UPDATE v2_threads SET stream_id='other' WHERE thread_id=?", (source,))
                if guard == "duplicate_open":
                    conn.execute("""INSERT INTO v2_thread_events (thread_id,operation,title,actor,created_at)
                        SELECT thread_id,operation,title,actor,created_at FROM v2_thread_events
                        WHERE thread_id=? AND operation='opened'""", (source,))

        await h.store.submit(protect)
        if guard in ("standing", "unknown"):
            standing = True if guard == "standing" else None
            h.ledger.public_append_standing_checker = lambda conn, key: standing if key == source else False
        args = dict(await request(h, tid), ruling_message_id="send-cleanup")
        if error is None:
            await check_missing_opening(h, tid)
            assert (await command(h, "finish", tid, caller=auth(h), **args))["state"] == "finished"
        else:
            with pytest.raises(ValueError, match=error):
                await command(h, "finish", tid, caller=auth(h), **args)
            assert (await command(h, "show", tid))["revision"] == args["expected_revision"]

    run(tmp_path, body)


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("action", ["finish", "park"])
@pytest.mark.retired_evolution_path
def test_desk_cleanup_accepts_exact_same_thread_operator_ruling(tmp_path, action):
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_answer import ANSWER, answer, bind, rpc, save, seat
    from test_thread_direct import prepare
    from test_thread_record import enable as append_enabled, opened

    async def journey(h):
        await prepare(h)

        def scope_lane(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                             (h.composite.config.stream_id, LANE))

        await h.store.submit(scope_lane)
        tid = await opened(h, "Cleanup target")
        other = await opened(h, "Different thread")
        desk = seat(h, SEAT_A)
        for identity in (tid, other):
            await command(h, "file", identity, caller=desk, home_lane=LANE, expected_filing=0)
        await append_enabled(h)
        await h.ledger.request("setting.set", {"name": tags.EVOLUTION, "value": "off"}, OPERATOR)
        sequence = await bind(h, tid)
        saved = await save(h, tid, "local-ruling", "Finish or park this thread")
        args = dict(await request(h, tid), ruling_message_id="local-ruling")
        if action == "park":
            args["due_at"] = "2099-01-01T00:00:00Z"
        if action == "park":
            with pytest.raises(ValueError, match="thread_pending_reply"):
                await command(h, action, tid, caller=desk, **args)
        await rpc(h, ANSWER, seat(h), request_id="ruling-answer", **answer(saved, sequence))
        args = dict(await request(h, tid), **{k: v for k, v in args.items()
                                             if k in ("ruling_message_id", "due_at")})
        wrong = dict(args, expected_revision=(await command(h, "show", other))["revision"])
        with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
            await command(h, action, other, caller=desk, **wrong)
        with pytest.raises(ValueError):
            await command(h, action, tid, caller=seat(h, SEAT_B), **args)
        if action == "park":
            with pytest.raises(ValueError):
                await command(h, action, tid, caller=OPERATOR, **args)
        before = await timeline(h, tid)
        # A forged operator-looking row must not gain authority.
        def set_origin(conn, origin):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_routes SET operator_origin=? WHERE input_identity='local-ruling'",
                             (origin,))

        await h.store.submit(lambda conn: set_origin(conn, None))
        with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
            await command(h, action, tid, caller=desk, **args)
        assert await timeline(h, tid) == before
        from _shared.advisor_rule import OPERATOR_ORIGIN
        await h.store.submit(lambda conn: set_origin(conn, OPERATOR_ORIGIN))
        result = await command(h, action, tid, caller=desk, **args)
        assert result["state"] == ("finished" if action == "finish" else "parked")
        assert (await command(h, action, tid, caller=desk, **args))["revision"] == result["revision"]
        with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
            await command(h, "reopen", tid, caller=desk,
                          **dict(await request(h, tid, "reopen-with-old-ruling"), ruling_message_id="local-ruling"))
        assert (await command(h, "show", other))["state"] == "open"
        assert (await h.ledger.request("setting.get", {"name": tags.EVOLUTION}, OPERATOR))["value"] == "off"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("action", ["finish", "park"])
@pytest.mark.parametrize("fault", ["none", "delete_user", "move_user", "delete_receipt", "move_route"])
@pytest.mark.retired_evolution_path
def test_same_thread_cleanup_requires_retained_admission_proof(tmp_path, action, fault):
    import thread_composite
    import thread_record
    from test_assistant_composite_addressing import SEAT_A, _run
    from test_thread_answer import ANSWER, answer, bind, rpc, save, seat
    from test_thread_direct import prepare
    from test_thread_record import enable, opened

    async def journey(h):
        await prepare(h)
        def scope(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                             (h.composite.config.stream_id, LANE))
        await h.store.submit(scope)
        origin = await opened(h, "Original")
        other = await opened(h, "Other")
        desk = seat(h, SEAT_A)
        for tid in (origin, other):
            await command(h, "file", tid, caller=desk, home_lane=LANE, expected_filing=0)
        await enable(h)
        await h.ledger.request("setting.set", {"name": tags.EVOLUTION, "value": "off"}, OPERATOR)
        sequence = await bind(h, origin)
        key = "proof-ruling"
        saved = await save(h, origin, key, "Close this thread")
        await rpc(h, ANSWER, seat(h), request_id="proof-answer", **answer(saved, sequence))
        source = thread_composite.ThreadSource(h.ledger, origin, key)
        target = other if fault == "move_route" else origin
        target_source = thread_composite.ThreadSource(h.ledger, target, key)
        def check(conn):
            with conn:
                row = thread_record.lookup(conn, key)
                assert thread_composite._admission_proven(conn, row, source)
                if fault == "none":
                    return
                if fault == "delete_user":
                    changed = conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (row["event_id"],))
                elif fault == "move_user":
                    changed = conn.execute("UPDATE session_event_tail SET stream_id=? WHERE event_id=?", ("thread:"+other, row["event_id"]))
                elif fault == "delete_receipt":
                    changed = conn.execute("DELETE FROM v2_send_receipts WHERE request_id=? AND to_stream_id=?", (key, source.stream))
                elif fault == "move_route":
                    changed = conn.execute("UPDATE v2_assistant_composite_routes SET stream_id=? WHERE route_id=?", (target_source.stream, row["route_id"]))
                assert changed.rowcount == 1, "Mutation did not apply"
                assert not thread_composite._admission_proven(conn, thread_record.lookup(conn,key), target_source)

        await h.store.submit(check)
        args = dict(await request(h, target), ruling_message_id=key)
        if action == "park":
            args["due_at"] = "2099-01-01T00:00:00Z"
        if fault == "none":
            result = await command(h, action, target, caller=desk, **args)
            assert result["state"] == ("finished" if action == "finish" else "parked")
        else:
            with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
                await command(h, action, target, caller=desk, **args)
            assert (await command(h, "show", target))["state"] == "open"
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("removed", [False, True])
@pytest.mark.retired_evolution_path
def test_historical_thread_operator_ruling_follows_status_source_visibility(tmp_path, monkeypatch, removed):
    import thread_composite
    import thread_status
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_answer import seat
    from test_thread_direct import install_transcript, native_event, prepare
    from test_thread_public_filing import turn
    from test_thread_record import enable

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)

        def scope(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                             (h.composite.config.stream_id, LANE))

        await h.store.submit(scope)
        key = "historical-ruling"
        args = await turn(h, SEAT_B, key)
        identity = args["thread_id"]
        desk = seat(h, SEAT_A)
        await command(h, "file", identity, caller=desk, home_lane=LANE, expected_filing=0)
        assert (await ledger.request("thread.append.v1", args, OPERATOR))["state"] == "admitted"
        await filing.tick()
        await native_event(h, SEAT_B, "Final answer", "assistant", "historical-final")
        await filing.tick()
        await filing.tick()
        await enable(h)
        await ledger.request("setting.set", {"name": tags.EVOLUTION, "value": "off"}, OPERATOR)

        def check(conn):
            with conn:
                source = thread_composite.ThreadSource(h.ledger, identity, key)
                route = thread_composite.route(conn, key)
                assert route["answered_by_event_id"]
                assert thread_composite._admission_proven(conn, route, source)
                subject = ("operator_message", source.stream, key)
                assert thread_status.resolve_source(conn, ledger, identity, SEAT_A, subject)
                if removed:
                    changed = conn.execute("""UPDATE v2_thread_tags SET retired_at=?
                        WHERE subject_kind=? AND subject_stream=? AND subject_id=?
                        AND target_kind='thread' AND target_id=? AND retired_at IS NULL""",
                        (tags.timestamp(), *subject, identity))
                    assert changed.rowcount == 1
                    assert thread_status.resolve_source(conn, ledger, identity, SEAT_A, subject) is None

        await h.store.submit(check)
        cleanup = dict(await request(h, identity), ruling_message_id=key)
        if removed:
            with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
                await command(h, "finish", identity, caller=desk, **cleanup)
        else:
            assert (await command(h, "finish", identity, caller=desk, **cleanup))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)
