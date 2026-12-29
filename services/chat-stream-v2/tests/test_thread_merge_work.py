"""Pending requests keep their original identity through Merge and Undo."""

import pytest

from sessions import VerbError
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_outbound_notices import _DelayedUserProof
from test_thread_record import APPEND, PENDING, STATUS, opened, rpc, show
from test_thread_wake import decide
from test_thread_work_notice import BODY, bind, drain, notices, setup as open_request
from thread_reply_duty import return_due
from thread_items import items

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def setup(h, lead):
    # Exercise reassignment of unfinished work on installations that allow such merges.
    await h.store.put("thread.close.check", "off")
    await open_request(h, lead=lead)


async def combine(h, target, key, action="merge"):
    if action == "merge.undo":
        return await rpc(h, "thread.merge.undo", **await split(h, target, key))
    return await decide(h, h.thread, action, key, survivor_id=target,
                        expected_survivor_revision=(await show(h, target))["revision"])


async def split(h, target, key, auth=None):
    result = await rpc(h, "thread.merge.undo.preview", *([auth] if auth else []),
                       thread_id=h.thread, survivor_id=target)
    return dict(thread_id=h.thread, survivor_id=target, request_id=key, reason="Separate work",
                expected_revision=result["expected_revision"],
                expected_survivor_revision=result["expected_survivor_revision"], work_tags=result["work_tags"])


def test_split_validates_the_complete_set_and_routes_reassigned_work(tmp_path, monkeypatch):
    import test_send_semantics
    from store import Store
    from test_thread_overlap import restart
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "undo.db")))

    async def journey(h):
        await setup(h, lead=None)
        target = await opened(h, "Destination")
        await rpc(h, "thread.lead.set", thread_id=target, stream=SEAT_B)
        await combine(h, target, "join")
        await rpc(h, APPEND, thread_id=target, request_id="second", input="Destination task")
        with pytest.raises(VerbError, match="unauthorized"):
            await split(h, target, "bad", seat(h, SEAT_B))
        desk = seat(h, SEAT_A)
        plan = await split(h, target, "split", desk)
        work = {item["work_id"]: item for item in plan["work_tags"]}
        one, two = work["request:first"], work["request:second"]
        assert one["thread_id"] == h.thread and two["thread_id"] == target
        for bad in (None, [], [one], [one, one], [one, dict(two, thread_id="other")],
                    [one, dict(two, work_id="request:ghost")]):
            with pytest.raises(VerbError, match="thread_work_tags_invalid"):
                await rpc(h, "thread.merge.undo", desk, **dict(plan, work_tags=bad))
            assert (await show(h, h.thread))["merged_into"] == target
        plan["work_tags"] = [dict(one, thread_id=target), dict(two, thread_id=h.thread)]
        with pytest.raises(VerbError, match="unauthorized"):
            await rpc(h, "thread.merge.undo", seat(h, SEAT_B), **plan)
        await rpc(h, "thread.merge.undo", desk, **plan)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await rpc(h, "thread.merge.undo", desk, **plan)
        with pytest.raises(VerbError, match="thread_request_conflict"):
            await rpc(h, "thread.merge.undo", desk, **dict(plan, work_tags=[one, two]))
        for identity, expected in [(h.thread, "second"), (target, "first")]:
            page = await rpc(h, PENDING, thread_id=identity, request_id="pending")
            assert [r["request_id"] for r in page["pending"]] == [expected]
            with pytest.raises(VerbError, match="thread_pending_reply"):
                await decide(h, identity, "retire", "early")
        await bind(h, SENDER)
        await return_due(h.composite)
        rows = await notices(h)
        assert len(rows) == 2
        for key, stream, origin in [("first", SEAT_B, h.thread), ("second", SENDER, target)]:
            notice, = [r for r in rows if r["recipient_stream_id"] == stream]
            assert f"thread read {origin} {key} " in notice["body"]
            ref = dict(thread_id=origin, original_request_id=key,
                       assignment_sequence=int(notice["body"].split("--assignment-sequence ")[1].split()[0]))
            view = await rpc(h, "thread.read.v2", seat(h, stream), request_id="lookup", **ref)
            assert view["input"] == (BODY if key == "first" else "Destination task")
            result = await rpc(h, "thread.answer.v2", seat(h, stream), request_id="reply", **ref,
                               dispatch_id=view["dispatch_id"], message="Done", state="final")
            assert result["state"] == "answered"
        await drain(h)
        assert not h.tmux.inputs
        for identity in (h.thread, target):
            assert not (await rpc(h, PENDING, thread_id=identity, request_id="clear"))["pending"]

    _run(tmp_path, journey, front_desk=True)


def test_desk_split_rechecks_open_work_and_protects_borrowed_inputs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=None)
        target = await opened(h, "Destination")
        desk = seat(h, SEAT_A)
        pair = dict(thread_id=h.thread, survivor_id=target)
        preview = await rpc(h, "thread.merge.preview", desk, **pair)
        await rpc(h, "thread.merge", desk, **pair, request_id="join", reason="Related",
                  expected_revision=preview["expected_revision"],
                  expected_survivor_revision=preview["expected_survivor_revision"])
        stale = await split(h, target, "split", desk)
        await rpc(h, APPEND, thread_id=target, request_id="later", input="Added after preview")
        current = await split(h, target, "split", desk)
        with pytest.raises(VerbError, match="thread_work_tags_invalid"):
            await rpc(h, "thread.merge.undo", desk, **dict(current, work_tags=stale["work_tags"]))
        assert (await show(h, h.thread))["merged_into"] == target
        for item in current["work_tags"]:
            item["thread_id"] = target if item["thread_id"] == h.thread else h.thread
        await rpc(h, "thread.merge.undo", desk, **current)
        # A new, empty thread can still be the sole owner of borrowed work.
        third = await opened(h, "Third")
        await combine(h, third, "rejoin")
        move = await split(h, third, "reassign")
        for item in move["work_tags"]:
            item["thread_id"] = third
        await rpc(h, "thread.merge.undo", **move)
        h.thread = third
        other = (await rpc(h, "thread.open", title="Unverified origin"))["thread_id"]
        with pytest.raises(VerbError, match="thread_public_append_unauthorized"):
            await combine(h, other, "bad")
        page = await rpc(h, PENDING, thread_id=third, request_id="verify")
        assert [r["request_id"] for r in page["pending"]] == ["later"]

    _run(tmp_path, journey, front_desk=True)


def test_split_assigns_open_question_and_report_independently(tmp_path, monkeypatch):
    from test_thread_assets import setup as assets_setup, ask, answer, status, get, publish, enable
    from test_thread_close import review

    async def journey(h):
        async with assets_setup(h, tmp_path, monkeypatch) as (origin, notify, assets):
            h.thread = origin
            assert (await notify.prompt(ask(h, origin)))["type"] == "prompt.ask.ok"
            assert (await assets.asset(publish(h, origin)))["type"] == "asset.publish.ok"
            target = await opened(h, "Second")
            await rpc(h, "thread.lead.set", thread_id=target, stream=SEAT_B)
            await combine(h, target, "join")
            plan = await split(h, target, "split")
            assert len(plan["work_tags"]) == 2
            question, = [r for r in plan["work_tags"] if r["work_id"] == "question:q-public"]
            question["thread_id"] = target
            await enable(h, "off")
            with monkeypatch.context() as patch:
                patch.setattr(notify, "report_assets", None)
                with pytest.raises(VerbError, match="thread_ledger_source_unavailable"):
                    await rpc(h, "thread.merge.undo", **dict(plan, work_tags=[question]))
                patch.setattr(h.server, "notify", None)
                with pytest.raises(VerbError, match="thread_ledger_source_unavailable"):
                    await split(h, target, "incomplete")
            for lock in (assets._review_lock, notify._host_transfer_lock):
                async with lock:
                    with pytest.raises(VerbError, match="thread_review_busy"):
                        await rpc(h, "thread.merge.undo", **plan)
                assert (await show(h, origin))["merged_into"] == target
            await rpc(h, "thread.merge.undo", **plan)
            await bind(h, SENDER)
            card, report = await status(notify), await get(assets)
            assert card["origin_thread_id"] == report["origin_thread_id"] == origin
            assert card["handler"]["stream_id"] == SEAT_B and report["handler"]["stream_id"] == SENDER
            with pytest.raises(VerbError, match="thread_question_pending"):
                await decide(h, target, "retire", "early")
            await review(assets, "review.set", review_status="approved")
            await h.queue.drain_once(force=True)
            assert (await decide(h, origin, "finish", "finish", evidence="resolved"))["state"] == "finished"
            # The automatic history tag must not return the transferred question to its old handler.
            overview = await rpc(h, "thread.list", overview=True, include_context=True)
            waiting = {row["thread_id"] for row in overview["threads"] if row["waiting"]}
            assert target in waiting and origin not in waiting
            await answer(notify)
            await h.queue.drain_once(force=True)
            assert h.inputs_at(SEAT_B) == 1 and (await status(notify))["state"] == "consumed"
            assert (await decide(h, target, "finish", "last", evidence="resolved"))["state"] == "finished"
            assert not await items(h)

    _run(tmp_path, journey, front_desk=True)


def reference(h, notice):
    thread, key, _, sequence, _ = notice["body"].split("thread read ")[1].split()[:5]
    assert (thread, key) == (h.thread, "first")
    return dict(thread_id=thread, original_request_id=key, assignment_sequence=int(sequence))


def seat(h, stream):
    return dict(token_verified=True, stream_id=stream, session_generation=h.gen[stream])


def test_split_fences_linked_report_feedback_and_pending_receipts(tmp_path, monkeypatch):
    from test_thread_assets import setup as assets_setup
    from test_thread_report_feedback import start, partial, call, actor

    async def journey(h):
        async with assets_setup(h, tmp_path, monkeypatch) as (origin, notify, assets):
            h.thread = origin
            await start(h, origin, notify, assets, monkeypatch)
            target = await opened(h, "Second")
            await rpc(h, "thread.lead.set", thread_id=target, stream=SEAT_B)
            await combine(h, target, "join")
            await partial(assets)
            plan = await split(h, target, "split")
            question, = [r for r in plan["work_tags"] if r["work_id"] == "question:review"]
            report, = [r for r in plan["work_tags"] if r["work_id"].startswith("report:")]
            report["thread_id"] = target
            with pytest.raises(VerbError, match="thread_work_tags_invalid"):
                await rpc(h, "thread.merge.undo", **plan)
            question["thread_id"] = target
            await rpc(h, "thread.merge.undo", **plan)
            await bind(h, SENDER)
            assert (await call(assets, "review.get", actor(h, SENDER)))["error_code"] == "asset_unauthorized"
            assert (await call(assets, "review.get", actor(h)))["type"] == "asset.review.get.ok"
            assert (await decide(h, origin, "finish", "finish", evidence="resolved"))["state"] == "finished"
            assert not await items(h)  # The report went with the other thread, and so does its feedback on the way.
            assert (await decide(h, target, "finish", "unfinished", evidence="pending"))["wait_code"] == "thread_report_pending"
            await h.queue.drain_once(force=True)
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)

    _run(tmp_path, journey, front_desk=True)


def test_merge_handoff_and_undo_before_final(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=SENDER)
        proof = h.comms.submission_proof = _DelayedUserProof()
        await return_due(h.composite)
        first, = await notices(h)
        old = reference(h, first)
        target = await opened(h, "Destination")
        await rpc(h, "thread.lead.set", thread_id=target, stream=SEAT_B)
        await combine(h, target, "join")
        await return_due(h.composite)
        await drain(h)
        assert not h.inputs_at(SENDER)
        assert h.inputs_at(SEAT_B) == 1
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, "thread.read.v2", seat(h, SENDER), request_id="old", **old)
        ref = reference(h, (await notices(h))[-1])
        auth = seat(h, SEAT_B)
        view = await rpc(h, "thread.read.v2", auth, request_id="read", **ref)
        assert view["input"] == BODY
        assert any(row["subject_id"] == "first" for row in view["entries"])
        final = dict(request_id="answer", dispatch_id=view["dispatch_id"], message="Done", state="final")
        await combine(h, target, "split", "merge.undo")
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, "thread.answer.v2", auth, **ref, **final)
        await combine(h, target, "again")
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, "thread.answer.v2", auth, **ref, **final)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 1  # prior input still lacks receipt proof
        proof.landed = True
        await drain(h)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 2
        fresh = reference(h, (await notices(h))[-1])
        before = await split(h, target, "undo")
        result = await rpc(h, "thread.answer.v2", auth, **fresh, **final)
        assert result["state"] == "answered"
        assert (await rpc(h, "thread.answer.v2", auth, **fresh, **final))["duplicate"]
        after = await split(h, target, "undo")
        assert before["work_tags"] and not after["work_tags"]
        with pytest.raises(VerbError, match="thread_work_tags_invalid"):
            await rpc(h, "thread.merge.undo", **dict(after, work_tags=before["work_tags"]))
        await rpc(h, "thread.merge.undo", **after)
        await bind(h, SENDER)
        await return_due(h.composite)
        await drain(h)
        assert not h.inputs_at(SENDER)
        assert (await rpc(h, STATUS, thread_id=h.thread, request_id="status",
                          original_request_id="first"))["state"] == "answered"
        for identity, expected in ((h.thread, 1), (target, 0)):
            page = await rpc(h, "timeline", thread=identity, full=True)
            assert sum(row["subject_id"] == result["publication_key"] for row in page["entries"]) == expected

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("source_pending", [True, False])
def test_unproven_origin_cannot_break_public_recovery(tmp_path, monkeypatch, source_pending):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=None)
        public = h.thread
        other = (await rpc(h, "thread.open", title="Unverified origin"))["thread_id"]
        h.thread, target = (public, other) if source_pending else (other, public)
        with pytest.raises(VerbError, match="thread_public_append_unauthorized"):
            await combine(h, target, "bad")
        assert (await show(h, h.thread))["merged_into"] is None
        page = await rpc(h, PENDING, thread_id=public, request_id="check")
        assert [r["request_id"] for r in page["pending"]] == ["first"]

    _run(tmp_path, journey, front_desk=True)


def test_unassigned_merge_alert_and_pending_pages(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=None)
        target = await opened(h, "Destination")
        await combine(h, target, "join")
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1
        with pytest.raises(VerbError, match="thread_pending_reply"):
            await decide(h, target, "retire", "premature")
        assert f"thread finish {target} " in (await notices(h))[0]["body"]
        await rpc(h, APPEND, thread_id=target, request_id="second", input="separate item")
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1
        page = await rpc(h, PENDING, thread_id=target, request_id="page1", limit=1)
        assert [r["request_id"] for r in page["pending"]] == ["first"]
        page = await rpc(h, PENDING, thread_id=target, request_id="page2", after_key=page["next_key"])
        assert [r["request_id"] for r in page["pending"]] == ["second"]
        await combine(h, target, "undo", "merge.undo")
        for thread, key in [(h.thread, "first"), (target, "second")]:
            page = await rpc(h, PENDING, thread_id=thread, request_id="check")
            assert [r["request_id"] for r in page["pending"]] == [key]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("file_merged", [True, False])
@pytest.mark.parametrize("transfer", [False, True])
def test_question_history_and_waiting_after_undo(tmp_path, monkeypatch, file_merged, transfer):
    from test_thread_assets import setup as assets_setup, ask, answer, status
    from thread_filing import ThreadLedgerFiling
    from thread_tags import live_tags

    async def journey(h):
        async with assets_setup(h, tmp_path, monkeypatch) as (origin, notify, _):
            filing = ThreadLedgerFiling(h.ledger)
            h.thread = origin
            assert (await notify.prompt(ask(h, origin)))["type"] == "prompt.ask.ok"
            target = await opened(h, "Second")
            await rpc(h, "thread.lead.set", thread_id=target, stream=SEAT_B)
            await combine(h, target, "join")
            if file_merged:
                await filing.tick()
            plan = await split(h, target, "split")
            question, = plan["work_tags"]
            owner = target if transfer else origin
            question["thread_id"] = owner
            await rpc(h, "thread.merge.undo", **plan)
            await bind(h, SENDER)
            await filing.tick()
            overview = await rpc(h, "thread.list", overview=True, include_context=True)
            assert {r["thread_id"] for r in overview["threads"] if r["waiting"]} == {owner}
            for key in (origin, target):
                assert (await show(h, key))["waiting_for_operator"] == (["q-public"] if key == owner else [])
            await answer(notify)
            await h.queue.drain_once(force=True)
            assert (await status(notify))["state"] == "consumed"
            await filing.tick()
            for kind in ("question", "answer"):
                history = await h.store.read_feature(lambda c: live_tags(c, (kind, "", "q-public")))
                assert [tag for tag in history if tag[0] == "thread"] == [("thread", origin)]

    _run(tmp_path, journey, front_desk=True)
