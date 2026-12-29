"""Report feedback stays on its original publication through lead replacement."""
import asyncio
import json

import pytest

from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_report_cards_real_assets import _card
from test_thread_assets import enable, publish, services, setup
from test_thread_registry import OPERATOR, command
from test_typed_question_cards import _ask
from thread_items import items

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def actor(h, sid=SEAT_B):
    return h.peer(stream_id=sid, session_generation=h.gen[sid])


async def call(assets, verb, auth=OPERATOR, **fields):
    return await assets.asset({"type": "asset." + verb, "stream_id": SENDER, "asset_id": "findings",
                               "expected_revision": 1, "_auth_context": auth, **fields})


async def start(h, identity, notify, assets, monkeypatch):
    monkeypatch.setenv("PENTACLE_REPORT_SCHEMA_2", "1")
    report = {"schema_version": 2, "title": "Findings", "sections": [
        {"id": key, "title": key, "needs_decision": True, "blocks": []} for key in ("first", "second")]}
    result = await assets.asset(dict(publish(h, identity), body=json.dumps(report)))
    assert result["type"] == "asset.publish.ok", result
    ask = _ask(_card(SENDER, 1, asset_id="findings"), "review", producer=SENDER, generation=h.gen[SENDER])
    result = await notify.prompt(dict(ask, thread_id=identity))
    assert result["type"] == "prompt.ask.ok", result
    comment = await call(assets, "comment.add", section_id="first", comment_id="note", body="Check first")
    assert comment["type"] == "asset.comment.add.ok", comment
    return result["question"]


async def partial(assets):
    result = await call(assets, "review.submit", question_id="review", submit_id="part")
    assert result.get("outcome") == "partial" and result["left"] == 1, result
    return result


def test_handler_reads_submitted_feedback_on_exact_row(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            await command(h, "lead.set", identity, stream=SEAT_B)
            result = await call(assets, "review.get", actor(h))
            assert result["type"] == "asset.review.get.ok", result
            assert result["review"]["comments"][0]["comment_id"] == "note"
    _run(tmp_path, body, front_desk=True)


def test_partial_notice_never_tells_former_lead(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            await command(h, "lead.set", identity, stream=SEAT_B)
            await h.queue.drain_once(force=True)
            assert not h.inputs_at(SENDER)
            await notify.recover_once()
            await h.queue.drain_once(force=True)
            assert h.inputs_at(SEAT_B) == 1
    _run(tmp_path, body, front_desk=True)


def test_partial_with_no_handler_remains_pending(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await command(h, "lead.clear", identity)
            await partial(assets)
            assert await assets._call("submit_pending", submit_id="part")
            assert await h.queue.drain_once(force=True) == 0
    _run(tmp_path, body, front_desk=True)


def test_verified_handler_replies_and_resolves_once_without_operator_authority(tmp_path, monkeypatch):
    from test_thread_post_wire import grant

    class Peer:
        remote_address = ("127.0.0.1", 12345)

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            await call(assets, "comment.add", section_id="second", comment_id="draft", body="secret draft")
            await command(h, "lead.set", identity, stream=SEAT_B)
            h.server.handlers.update(assets.wire_handlers())
            token = await grant(h, (SEAT_B, h.gen[SEAT_B]))

            async def wire(verb, **fields):
                msg = dict(type="asset." + verb, stream_token=token, stream_id=SENDER,
                           from_stream_id=SEAT_B, asset_id="findings", expected_revision=1,
                           _auth_context=OPERATOR, author="operator", resolved_by=SENDER)
                msg.update(fields)
                return (await h.server._dispatch(json.dumps(msg), websocket=Peer()))[0]

            result = await wire("comments.list")
            assert result["type"] == "asset.comments.list.ok", result
            assert [r["comment_id"] for r in result["comments"]] == ["note"]
            assert "secret draft" not in str(await wire("review.get"))
            for verb, fields in [
                ("comment.resolve", {"comment_id": "draft"}),
                ("comment.add", {"body": "new", "section_id": "first"}),
                ("comment.edit", {"body": "rewrite", "comment_id": "note"}),
                ("review.submit", {"question_id": "review", "submit_id": "part"}),
                ("section.accept", {"section_id": "second", "accepted": True}),
                ("delete", {}), ("review.get", {"expected_revision": 2}),
                ("review.get", {"stream_id": SEAT_B}), ("get", {"asset_id": "other"}),
            ]:
                reply = await wire(verb, **fields)
                assert reply.get("type") == "asset.error", reply
            reply = await wire("comment.add", parent_comment_id="note", body="Fixed")
            assert reply["comment"]["author"] == SEAT_B, reply
            result = await wire("comment.resolve", comment_id="note")
            assert result["comment"]["resolved_by"] == SEAT_B
            assert (await wire("comment.resolve", comment_id="note"))["type"] == "asset.error"
            assert (await wire("comment.resolve", comment_id="note", resolved=False))["type"] == "asset.error"
            report = (await wire("get"))["asset"]
            assert report["author"] == {"stream_id": SENDER, "generation": h.gen[SENDER]}
            assert report["handler"] == {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("phase", ["before_queue", "after_queue", "after_proof"])
def test_interrupted_partial_recovers_once_after_reassignment(tmp_path, monkeypatch, phase):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            if phase == "before_queue":
                async def interrupted(receipt):
                    raise OSError("interrupted")
                monkeypatch.setattr(notify, "deliver_report_submit", interrupted)
                result = await call(assets, "review.submit", question_id="review", submit_id="part")
                assert result["type"] == "asset.error"
            else:
                await partial(assets)
            if phase == "after_proof":
                async def skip_ack(submit_id):
                    pass
                monkeypatch.setattr(assets, "feedback_delivered", skip_ack)
                assert await h.queue.drain_once(force=True) == 1
            assert await assets.pending_feedback("part")
            await enable(h, "off")
            await command(h, "lead.set", identity, stream=SEAT_B)
        async with services(h, tmp_path) as (notify, assets):
            await assets.recover_submits()
            await partial(assets)
            await h.queue.drain_once(force=True)
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 0
            assert not await assets.pending_feedback("part")
            assert h.inputs_at(SENDER if phase == "after_proof" else SEAT_B) == 1
            assert len(h.tmux.inputs) == 1
            assert (await call(assets, "review.get", actor(h)))["review"]["comments"][0]["comment_id"] == "note"
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("change", ["unassigned", "after_queue", "before_submit"])
def test_final_review_follows_assignment_and_resolves_once(tmp_path, monkeypatch, change):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            question = await start(h, identity, notify, assets, monkeypatch)
            accepted = await call(assets, "section.accept", section_id="second", accepted=True)
            assert accepted.get("accepted"), accepted
            if change == "unassigned":
                await command(h, "lead.clear", identity)
            elif change == "before_submit":
                await command(h, "lead.set", identity, stream=SEAT_B)
            result, repeat = await asyncio.gather(
                call(assets, "review.submit", question_id="review", submit_id="final"),
                call(assets, "review.submit", question_id="review", submit_id="another"))
            assert repeat["type"] == "asset.error", repeat
            assert result.get("outcome") == "feedback", result
            assert await assets.pending_feedback("final")
            replay = await call(assets, "review.submit", question_id="review", submit_id="final")
            assert result == replay
            if change == "unassigned":
                assert await h.queue.drain_once(force=True) == 0
            if change != "before_submit":
                await command(h, "lead.set", identity, stream=SEAT_B)
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 1
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)
            assert not await assets.pending_feedback("final")
            resolved = await notify._db.call("get_agent_question", "review")
            assert resolved["state"] == "consumed" and resolved["answer"]["selections"] == ["feedback"]
            assert resolved["notification_id"] == question["notification_id"]
            assert resolved["producer_stream_id"] == SENDER
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 0
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("submit_id,restrict", [
    pytest.param("part", False, id="part"),
    pytest.param("final", False, id="final"),
    pytest.param("final", True, id="final-restricted"),
])
def test_ambiguous_feedback_is_never_retried_or_redirected(tmp_path, monkeypatch, submit_id, restrict):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            if submit_id == "final":
                await call(assets, "section.accept", section_id="second", accepted=True)
            await call(assets, "review.submit", question_id="review", submit_id=submit_id)
            notice, = await h.store.list_outbound_notice_ids(force=True)
            assert await h.store.claim_outbound_notice(notice, owner="fixture", lease_s=30)
            await h.store.fail_outbound_notice(notice, owner="fixture", error="uncertain",
                                               next_action="inspect", next_attempt_at=0)
            assert await h.queue.drain_once(force=True) == 0
            await command(h, "lead.set", identity, stream=SEAT_B)
            if restrict:
                def change_audience(conn):
                    with conn:
                        conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                                     (identity, "restricted", "operator:other", "fixture", "{}"))

                await h.store.submit(change_audience)
                replay = await call(assets, "review.submit", question_id="review", submit_id=submit_id)
                assert replay["error_code"] == "asset_unauthorized"
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 0
            assert await assets.pending_feedback(submit_id)
            assert await h.store.list_outbound_notice_ids(force=True) == [notice]
            assert not h.tmux.inputs
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("verb", ["comments.send_to_chat", "review.set"])
def test_standalone_bound_v1_decision_tracks_handler_once(tmp_path, monkeypatch, verb):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            published = await assets.asset(publish(h, identity))
            assert published["type"] == "asset.publish.ok"
            if verb == "comments.send_to_chat":
                result = await call(assets, "comment.add", section_id="s1", block_id="b1",
                                    body="Check this", comment_id="v1", author="forged")
                assert result["type"] == "asset.comment.add.ok", result
            await command(h, "lead.set", identity, stream=SEAT_B)
            refused = await call(assets, "review.set", review_status="changes_requested")
            assert refused["type"] == "asset.error"
            before = await call(assets, "comments.list", actor(h))
            assert before.get("comments") == [], before
            assert (await call(assets, verb, actor(h), review_status="approved"))["type"] == "asset.error"
            await command(h, "lead.clear", identity)
            outcome = await call(assets, verb, review_status="approved")
            assert outcome["type"] == "asset." + verb + ".ok", outcome
            assert (await call(assets, verb, review_status="approved"))["type"] == "asset.error"
            pending, = await assets._call("pending_submits")
            assert pending["origin_thread_id"] == identity
            assert not h.tmux.inputs
        async with services(h, tmp_path) as (notify, assets):
            await command(h, "lead.set", identity, stream=SEAT_B)
            await assets.recover_submits()
            assert await h.queue.drain_once(force=True) == 1
            assert not await assets._call("pending_submits")
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)
            if verb == "comments.send_to_chat":
                sent, = (await call(assets, "comments.list", actor(h)))["comments"]
                assert sent["author"] == "operator"
                resolved = await call(assets, "comment.resolve", actor(h), comment_id="v1", resolved_by=SENDER)
                assert resolved["comment"]["resolved_by"] == SEAT_B, resolved
                assert (await call(assets, "comment.resolve", actor(h), comment_id="v1"))["type"] == "asset.error"
    _run(tmp_path, body, front_desk=True)


def test_bound_revision_cannot_use_two_decision_paths(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await assets.asset(publish(h, identity))
            ask = _ask(_card(SENDER, 1, asset_id="findings"), "review", producer=SENDER, generation=h.gen[SENDER])
            assert (await notify.prompt(dict(ask, thread_id=identity)))["type"] == "prompt.ask.ok"
            assert (await call(assets, "review.set", review_status="approved"))["type"] == "asset.error"
            response = await notify.prompt({"type": "prompt.answer", "question_id": "review",
                                            "selections": ["accept"], "_auth_context": OPERATOR})
            assert response["type"] == "prompt.answer.ok", response
            assert (await call(assets, "comments.send_to_chat"))["type"] == "asset.error"
            again = _ask(_card(SENDER, 1, asset_id="findings"), "new-review", producer=SENDER, generation=h.gen[SENDER])
            assert (await notify.prompt(dict(again, thread_id=identity)))["type"] == "prompt.error"
    _run(tmp_path, body, front_desk=True)


def test_finished_binding_allows_read_and_replay_only(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            first = await partial(assets)
            await call(assets, "section.accept", section_id="second", accepted=True)
            assert (await call(assets, "review.submit", question_id="review", submit_id="end"))["left"] == 0
            await h.queue.drain_once(force=True)
            from test_thread_lifecycle import decision
            resolved = await call(assets, "comment.resolve", actor(h, SENDER), comment_id="note")
            assert resolved["type"] == "asset.comment.resolve.ok", resolved
            await decision(h, "finish", identity, "finish", evidence="resolved")
            assert await partial(assets) == first
            assert (await call(assets, "review.get"))["type"] == "asset.review.get.ok"
            assert (await call(assets, "section.accept", section_id="second", accepted=True))["error_code"] == "asset_unauthorized"
    _run(tmp_path, body, front_desk=True)


def test_the_desk_settles_an_open_comment_of_a_finished_thread(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            h.composite.thread_ledger = h.ledger
            await start(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            await call(assets, "section.accept", section_id="second", accepted=True)
            assert (await call(assets, "review.submit", question_id="review", submit_id="end"))["left"] == 0
            await h.queue.drain_once(force=True)
            from test_thread_lifecycle import decision
            await decision(h, "finish", identity, "finish", evidence="unresolved")
            row = (await items(h))["report"]
            assert row["label"].startswith("Answer the comments on the report") and row["due_at"]
            assert (await call(assets, "comment.resolve", actor(h, SENDER), comment_id="note"))["type"] == "asset.error"
            resolved = await call(assets, "comment.resolve", actor(h, SEAT_A), comment_id="note")
            assert resolved["type"] == "asset.comment.resolve.ok", resolved
            await h.composite.owed.tick()
            assert not await items(h)
    _run(tmp_path, body, front_desk=True)


def test_bound_feedback_cannot_cross_a_revoked_audience(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            await command(h, "lead.set", identity, stream=SEAT_B)

            def restrict(conn):
                with conn:
                    conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                                 (identity, "restricted", "operator:other", "fixture", "{}"))

            await h.store.submit(restrict)
            for auth in (actor(h), OPERATOR):
                assert (await call(assets, "review.get", auth))["error_code"] == "asset_unauthorized"
                assert (await call(assets, "comment.resolve", auth, comment_id="note"))["type"] == "asset.error"
            replay = await call(assets, "review.submit", question_id="review", submit_id="part")
            assert replay["error_code"] == "asset_unauthorized"
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 0 and not h.tmux.inputs
            assert await assets.pending_feedback("part")
    _run(tmp_path, body, front_desk=True)


def test_reused_stream_requires_current_generation_and_assignment(tmp_path, monkeypatch):
    from test_thread_direct import close_lead

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            await close_lead(h, {"stream_id": SENDER, "generation": h.gen[SENDER]})
            row = await h.sessions.open(*SENDER.split(":"), provider="claude", pane_status="pane_alive")
            current = h.peer(session_generation=row["session_generation"])
            assert (await call(assets, "review.get", current))["type"] == "asset.error"
            await command(h, "lead.set", identity, stream=SENDER)
            for auth in (h.peer(), dict(current, token_verified=False), dict(current, scope="other"),
                         dict(current, scoped_principal="other"), dict(current, service_authenticated=True)):
                result = await call(assets, "comment.resolve", auth, comment_id="note")
                assert result["type"] == "asset.error", result
            assert await h.queue.drain_once(force=True) == 0
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 1
            result = await call(assets, "comment.resolve", current, comment_id="note")
            assert result["comment"]["resolved_by"] == SENDER
            report = (await call(assets, "get", current))["asset"]
            assert report["handler"]["generation"] != report["author"]["generation"] == h.gen[SENDER]
    _run(tmp_path, body, front_desk=True)


def test_reassignment_cannot_overtake_authorized_comment_write(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            await command(h, "lead.set", identity, stream=SEAT_B)
            started, release = asyncio.Event(), asyncio.Event()
            invoke = assets._fenced_call

            async def pause(method, **kwargs):
                if method == "review_write":
                    started.set()
                    await release.wait()
                return await invoke(method, **kwargs)

            monkeypatch.setattr(assets, "_fenced_call", pause)
            change = asyncio.create_task(call(assets, "comment.resolve", actor(h), comment_id="note"))
            await asyncio.wait_for(started.wait(), 3)
            move = asyncio.create_task(command(h, "lead.set", identity, stream=SENDER))
            await asyncio.sleep(0)
            assert not move.done()
            release.set()
            resolved, _ = await asyncio.wait_for(asyncio.gather(change, move), 3)
            assert resolved["comment"]["resolved_by"] == SEAT_B
            result = await call(assets, "comment.resolve", actor(h), comment_id="note")
            assert result["error_code"] == "asset_unauthorized"
    _run(tmp_path, body, front_desk=True)


def test_bound_publish_and_question_admission_do_not_invert_locks(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            ask = _ask(_card(SENDER, 1, asset_id="findings"), "review", producer=SENDER, generation=h.gen[SENDER])
            published = asyncio.Event()
            entered = asyncio.Event()
            original = assets._broadcast_update
            project = notify.project_host_transfer

            async def interleave(record):
                published.set()
                await entered.wait()
                await original(record)

            async def transfer():
                entered.set()
                await project()

            monkeypatch.setattr(assets, "_broadcast_update", interleave)
            monkeypatch.setattr(notify, "project_host_transfer", transfer)
            publishing = asyncio.create_task(assets.asset(publish(h, identity)))
            await asyncio.wait_for(published.wait(), 3)
            asking = asyncio.create_task(notify.prompt(dict(ask, thread_id=identity)))
            report, question = await asyncio.wait_for(asyncio.gather(publishing, asking), 3)
            assert report["type"] == "asset.publish.ok" and question["type"] == "prompt.ask.ok"
    _run(tmp_path, body, front_desk=True)


def test_unbound_v1_preserves_the_existing_review_flow(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            ordinary = publish(h, identity)
            del ordinary["thread_id"]
            assert (await assets.asset(ordinary))["type"] == "asset.publish.ok"
            request = {"stream_id": SENDER, "asset_id": "findings", "_auth_context": OPERATOR}
            comment = await assets.asset(dict(request, type="asset.comment.add", section_id="s1",
                                              block_id="b1", body="Please check"))
            assert comment["type"] == "asset.comment.add.ok", comment
            sent = await assets.asset(dict(request, type="asset.comments.send_to_chat"))
            assert sent["unresolved"] == 1
            approved = await assets.asset(dict(request, type="asset.review.set", review_status="approved"))
            assert approved["asset"]["review_status"] == "approved"
            assert not await assets._call("pending_submits")
            await command(h, "lead.set", identity, stream=SEAT_B)
            assert (await call(assets, "comments.list", actor(h)))["error_code"] == "asset_unauthorized"
    _run(tmp_path, body, front_desk=True)


def test_unrelated_report_with_same_id_does_not_grant_access(tmp_path, monkeypatch):
    from test_thread_registry import opened

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            other = await opened(h, "Unrelated")
            await command(h, "lead.set", other, stream=SEAT_B)
            result = await assets.asset(dict(publish(h, other), stream_id=SEAT_B, _auth_context=actor(h)))
            assert result["type"] == "asset.publish.ok", result
            for verb in ("get", "comments.list", "comment.resolve"):
                denied = await call(assets, verb, actor(h), comment_id="note", thread_id=other)
                assert denied["error_code"] == "asset_unauthorized"
            wrong = await call(assets, "comment.resolve", actor(h), stream_id=SEAT_B, comment_id="note")
            assert wrong["type"] == "asset.error"
            assert (await call(assets, "review.get"))["review"]["comments"][0]["comment_id"] == "note"
    _run(tmp_path, body, front_desk=True)


def test_final_recovery_after_decision_and_before_enqueue(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await call(assets, "section.accept", section_id="second", accepted=True)

            async def interrupted(record):
                raise ConnectionError("interrupted after saving the decision")

            monkeypatch.setattr(notify, "_queue_answer", interrupted)
            await call(assets, "review.submit", question_id="review", submit_id="final")
            assert await assets.pending_feedback("final")
            assert not h.tmux.inputs
            await enable(h, "off")
            await command(h, "lead.set", identity, stream=SEAT_B)
        async with services(h, tmp_path) as (notify, assets):
            await assets.recover_submits()
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 1
            assert not await assets.pending_feedback("final")
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)
            replay = await call(assets, "review.submit", question_id="review", submit_id="final")
            assert replay["outcome"] == "feedback"
            assert (await notify._db.call("get_agent_question", "review"))["state"] == "consumed"
            assert await h.queue.drain_once(force=True) == 0
    _run(tmp_path, body, front_desk=True)


def test_finished_standalone_review_stays_readable_and_cannot_reopen(tmp_path, monkeypatch):
    from test_thread_lifecycle import decision

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await assets.asset(publish(h, identity))
            approved = await call(assets, "review.set", review_status="approved")
            assert approved["delivery"]["status"] == "pending"
            assert await h.queue.drain_once(force=True) == 1
            assert not await assets._call("pending_submits")
            await decision(h, "finish", identity, "finish", evidence="resolved")
            assert (await call(assets, "get"))["asset"]["review_status"] == "approved"
            denied = await call(assets, "review.set", review_status="pending_review")
            assert denied["error_code"] == "asset_unauthorized"
    _run(tmp_path, body, front_desk=True)


def test_later_publication_cannot_receive_an_older_decision(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await start(h, identity, notify, assets, monkeypatch)
            await call(assets, "section.accept", section_id="second", accepted=True)
            await call(assets, "review.submit", question_id="review", submit_id="first")
            previous = await assets.report_row(SENDER, "findings")
            updated = await assets.asset(dict(publish(h, identity), body=previous["body"].replace("Findings", "Updated")))
            assert updated["asset"]["revision"] == 2, updated
            await command(h, "lead.set", identity, stream=SEAT_B)
            denied = await call(assets, "review.submit", question_id="review", submit_id="first")
            assert denied["error_code"] == "report_stale"
            assert (await call(assets, "review.get", actor(h)))["error_code"] == "report_stale"
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 0
            assert not h.tmux.inputs
            receipt = await assets.pending_feedback("first")
            assert receipt["result"]["revision"] == 1 and receipt["origin_thread_id"] == identity
    _run(tmp_path, body, front_desk=True)
