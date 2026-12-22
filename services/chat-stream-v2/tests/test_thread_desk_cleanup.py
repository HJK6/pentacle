"""Only the bound desk can record the operator's ordinary filed-thread cleanup."""
import pytest

import thread_tags as tags
from test_assistant_owed import ROOT, auth, owed, reply
from test_thread_brief import LANE
from test_thread_filing import run_with_questions, seed_question
from test_thread_organization import lanes
from test_thread_publish_tags import run
from test_thread_registry import OPERATOR, command, configure, tag, timeline


async def setup(h):
    await configure(h)
    await h.store.submit(lanes)
    await h.ledger.request("setting.set", {"name": tags.APPEND_V2, "value": "on"}, OPERATOR)
    approval = await h.route("operator-approval")
    await h.composite.publish(reply(h, approval), actor_stream_id=ROOT)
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
        result = await h.composite.publish(reply(h, route, owes="relay"), actor_stream_id=ROOT)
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
            (OPERATOR, "finish", {}), (desk, "retire", {}), (desk, "defer", {}),
            (desk, "merge", {}), (desk, "merge.undo", {}), (desk, "park", {}),
            (desk, "finish", dict(ruling_message_id="unknown")),
            (desk, "finish", dict(request_id="")), (desk, "finish", dict(reason="")),
            (desk, "finish", dict(successor_id=tid)),
        ]:
            with pytest.raises(ValueError):
                await command(h, action, tid, caller=who, **(args | updates))
        other = (await command(h, "open", caller=desk, title="Unfiled"))["thread_id"]
        with pytest.raises(ValueError):
            await command(h, "finish", other, caller=desk, **await request(h, other))
        assert await timeline(h, tid) == before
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
        for action in ("finish", "park"):
            args = await request(h, tid)
            if action == "park":
                args["due_at"] = "2099-01-01T00:00:00Z"
            with pytest.raises(ValueError, match="thread_question_pending|thread_pending_reply"):
                await command(h, action, tid, caller=auth(h), **args)
        assert await timeline(h, tid) == before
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


@pytest.mark.parametrize("mode", ["home", "private", "standing", "append_off", "old_generation"])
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
        if mode == "append_off":
            await h.ledger.request("setting.set", {"name": tags.APPEND_V2, "value": "off"}, OPERATOR)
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
        with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
            await command(h, action, tid, caller=desk, **dict(args, request_id="another"))
        assert len(await timeline(h, tid)) == len(before) + 1

    run(tmp_path, body)
