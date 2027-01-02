"""Rolling decisions exercise the authenticated ledger, real questions and final transaction."""

import asyncio
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
import json

import pytest

from _shared.notifications_store import NotificationStore
from _shared.question_card import validate_question_card
import thread_rolling as rolling
import thread_registry as registry
import thread_review_events as events
import thread_tags as tags
from test_thread_finish_notice import prepared, settle, updates
from test_thread_lead_moves import auth
from test_thread_post_wire import daemon
from test_thread_registry import OPERATOR, command
from test_thread_review import answered, cleanup, missed_items, reminder, reviewed, rotate, switch, turn
from test_thread_status_enforcement import notice_rows
from test_thread_status import input_source, update

CLOSE = {"kind": "close", "reason": "You asked for review before closing.", "show_first_message_id": "preview"}
FINISH = {"kind": "finish", "reason": "Decisions filed", "ruling_message_id": "ruling"}


@asynccontextmanager
async def live(tmp_path, *, preview=True, active=True):
    async with daemon(tmp_path) as h:
        h.desk, h.phones = await prepared(h)
        h.ledger.questions_path = str(tmp_path / "rolling.db")
        with closing(NotificationStore(h.ledger.questions_path)) as h.db:
            if preview:
                source = await input_source(h, "preview", "Show me before closing.")
                await update(h, "accounted", [{"kind": "mark", "source": source, "classification": "query"}])
                await answered(h)
            if not active:
                # Exercise manual cutover from a saved off, even after defaults change.
                await switch(h, tags.ROLLING, "off")
            await switch(h, tags.CLOSE_CHECK, "on")
            h.plan = await command(h, "due", caller=h.desk, preview=True)
            if active:
                await enable(h, h.plan)
            try:
                yield h
            finally:
                await settle()


async def enable(h, plan):
    return await h.ledger.request("setting.set", dict(name=tags.ROLLING, value="on",
                                                     expected_review=plan["digest"]), OPERATOR)


async def show(h):
    return await command(h, "show", h.thread, include_context=True)


async def state(h):
    row = await show(h)
    for view in ({"view": "open_attention"}, {}):
        listing = await command(h, "list", overview=True, include_context=True, **view)
        listed, = [item for item in listing["threads"] if item["thread_id"] == h.thread]
        assert row["rolling"] == listed["rolling"]
    return row["rolling"]


async def suggest(h, review=CLOSE):
    await reviewed(h, h.desk, review=review)
    return (await state(h))["proposal"]


def tap(card, choice="approve", key="tap", **extra):
    question = card["question"]
    return dict(revision=card["revision"], request_id=key, question_id=question["question_id"],
                notification_id=question["notification_id"], selections=[choice] if choice else [], **extra)


async def send(h, args, caller=OPERATOR):
    return await command(h, "review.answer", h.thread, caller=caller, **args)


def origin_notices(h):
    return [call.args[0] for call in h.composite.broadcast.await_args_list
            if call.args[0]["type"] == "assistant.thread_origins.changed"]


@pytest.mark.asyncio
async def test_review_refresh_keeps_home_labels(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        h.composite.broadcast.reset_mock()
        monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", h.composite.config.name)
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Waiting for a reply."})
        await events.drain(h.ledger)
        refresh = dict(type="assistant.thread_origins.changed", stream_id=h.ledger.composite_stream, refresh_only=True)
        assert origin_notices(h) == [refresh, dict(refresh, list_only=True)]


@pytest.mark.asyncio
async def test_finish_on_placement_with_existing_authority_and_one_milestone(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        assert "proposal" not in await state(h)
        monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", h.composite.config.name)
        result = await reviewed(h, h.desk, review=FINISH)
        assert result["outcome"] == "closed"
        assert origin_notices(h) == [dict(type="assistant.thread_origins.changed",
                                          stream_id=h.ledger.composite_stream, refresh_only=True)]
        await settle()
        assert (await show(h))["state"] == "finished"
        assert len(h.phones.sent) == 1
        assert len([item for item in await updates(h) if item["kind"] == "milestone"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["confirming", "recovery"])
async def test_no_review_ends_a_thread_that_is_changing_its_agent(tmp_path, stage):
    async with live(tmp_path) as h:
        card = await suggest(h)

        def changing(conn):
            with conn:
                conn.execute("""INSERT INTO v2_thread_replacements (operation_id,thread_id,actor,request_id,payload_hash,
                    spawn_key,source_stream,source_generation,target_json,input_cursor,state,started_at,deadline)
                    VALUES ('change',?,'daemon','change','','change','old','one','{}',0,?,?,?)""",
                    (h.thread, stage, tags.timestamp(), tags.timestamp()))
        await h.ledger.write(changing)
        if stage == "recovery":  # Nothing goes on by itself any more. The finish ends it.
            result = await reviewed(h, h.desk, review=FINISH)
            assert result["wait_code"] == "thread_show_first"  # The operator asked to see it, not the change of agent.
            return
        assert "proposal" not in await state(h)
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await send(h, tap(card))
        with pytest.raises(ValueError, match="thread_replacement_pending"):
            await reviewed(h, h.desk, review=FINISH)
        assert (await show(h))["state"] == "open"


@pytest.mark.asyncio
async def test_explicit_preview_dismiss_recover_and_replay(tmp_path):
    async with live(tmp_path) as h:
        card = await suggest(h)
        envelope = card["question"]["envelope"]
        assert envelope["body"] == CLOSE["reason"]
        assert validate_question_card(envelope["card"], response_mode=envelope["response_mode"],
                                      options=envelope["options"]) == {"v": 1, "kind": "decision"}
        assert h.db.list_agent_questions(open_only=True) == [] and not h.phones.sent
        first = tap(card, "not_now")
        assert (await send(h, first))["outcome"] == "dismissed"
        assert (await send(h, first))["outcome"] == "dismissed"
        with pytest.raises(ValueError, match="thread_review_request_conflict"):
            await send(h, tap(card))
        hidden = await state(h)
        assert hidden["proposal"]["dismissed"] and "hold" not in hidden
        assert (await cleanup(h, h.desk))["wait_code"] == "thread_show_first"
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await send(h, tap(card, key="stale"))
        restored = await suggest(h)
        assert restored["dismissed"]
        reworded = await suggest(h, dict(CLOSE, reason="Please review the finished conversation."))
        assert reworded["dismissed"] and reworded["revision"] != restored["revision"]
        restored = await suggest(h)
        assert restored["dismissed"]
        action = tap(restored, key="accept")
        responses = await asyncio.gather(send(h, action), send(h, action))
        assert responses[0] == responses[1] == {"request_id": "accept", "thread_id": h.thread, "outcome": "closed"}
        await settle()
        assert len(h.phones.sent) == 1
        assert (await show(h))["state"] == "finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("first,then", [("state", "revision"), ("revision", "state")])
async def test_a_dismissed_merge_stays_dismissed_in_both_forms_of_the_revision(tmp_path, first, then):
    """The version before the last update named the state of the survivor in another way. The card is still the same."""
    async with live(tmp_path) as h:
        survivor = (await command(h, "open", caller=h.desk, title="Survivor"))["thread_id"]
        await reviewed(h, h.desk, identity=survivor)

        async def merge(form):
            named = await h.store.read_feature(lambda c: getattr(registry, form)(c, survivor, h.ledger.questions_path))
            return await suggest(h, dict(kind="merge", reason="Same trail maps", survivor_id=survivor,
                                         expected_survivor_revision=named))

        card = await merge(first)
        assert not card["dismissed"]
        assert (await send(h, tap(card, "not_now")))["outcome"] == "dismissed"
        assert (await merge(then))["dismissed"] and (await merge(first))["dismissed"]
        await command(h, "rename", survivor, title="Trails")
        await reviewed(h, h.desk, identity=survivor)
        assert not (await merge(then))["dismissed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [None, "approve", "keep_open", "not_now"])
async def test_note_is_one_preserved_answer_never_permission(tmp_path, choice):
    async with live(tmp_path) as h:
        card = await suggest(h)
        args = tap(card, choice, text="Only after QA")
        assert (await send(h, args))["outcome"] == "feedback"
        assert (await send(h, args))["outcome"] == "feedback"
        assert (await show(h))["state"] == "open" and "hold" not in await state(h)
        row, = await h.store.read_feature(lambda c: c.execute(
            "SELECT answer_json FROM v2_thread_review_answers").fetchall())
        answer = json.loads(row[0])
        assert answer["selections"] == args["selections"] and answer["custom_text"] == args["text"]
        await events.drain(h.ledger)
        await events.drain(h.ledger)
        notice, = await review_notices(h)
        assert notice["recipient_stream_id"] == h.source[0]
        assert notice["body"].count(args["text"]) == 1 and str(args["selections"]) in notice["body"]
        assert not h.phones.sent


@pytest.mark.asyncio
async def test_hold_release_and_questions_are_independent(tmp_path):
    async with live(tmp_path) as h:
        card = await suggest(h)
        assert (await send(h, tap(card, "keep_open")))["outcome"] == "held"
        hold = (await state(h))["hold"]
        assert hold["until"] is None
        h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "one", "dedup_key": "one", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Which?", "body": "Choose",
            "response_mode": "free_text"})
        held = await state(h)
        assert held["question_ids"] == ["one"] and "proposal" not in held
        release = dict(request_id="release", revision=held["hold"]["revision"], release_hold=True)
        assert (await send(h, release))["outcome"] == "released"
        assert (await state(h)) == {"question_ids": ["one"]}
        with pytest.raises(ValueError, match="thread_question_pending"):
            await suggest(h)


@pytest.mark.asyncio
async def test_new_admission_invalidates_card_even_before_lead_filing(tmp_path):
    async with live(tmp_path) as h:
        card = await suggest(h)
        await input_source(h, "late", "Wait for the new requirements")
        assert "proposal" not in await state(h)
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await send(h, tap(card))
        assert (await show(h))["state"] == "open"
        await answered(h)
        # Nobody has saved it yet. That no longer stops the close, the desk takes it over.
        assert (await suggest(h))["kind"] == "close"


@pytest.mark.asyncio
async def test_card_cannot_be_forged_or_forwarded_to_replacement(tmp_path):
    async with live(tmp_path) as h:
        card = await suggest(h)
        for caller in (auth(h.source), h.desk, dict(OPERATOR, scoped_principal=True)):
            with pytest.raises(ValueError, match="unauthorized"):
                await send(h, tap(card), caller)
        for key in ("question_id", "notification_id", "revision"):
            with pytest.raises(ValueError, match="thread_revision_conflict"):
                await send(h, dict(tap(card), **{key: "other"}))
        await rotate(h)
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await send(h, tap(card))
        assert (await show(h))["state"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("waits", [False, True])
@pytest.mark.parametrize("word", ["not_now", "keep_open", "feedback"])
async def test_a_card_answered_on_one_device_closes_nothing_from_another(tmp_path, monkeypatch, word, waits):
    from test_thread_task import waits as hold_up

    phone = dict(OPERATOR, operator_principal="operator:phone")
    async with live(tmp_path) as h:
        card = await suggest(h)  # Both devices show it.
        reasons = hold_up(monkeypatch) if waits else []
        if waits:
            with pytest.raises(ValueError, match="thread_report_pending"):
                await send(h, tap(card, key="first"))
        answer = tap(card, None, key="word", text="Wait, one more question.") if word == "feedback" else tap(card, word, key="word")
        said = await send(h, answer, phone)
        assert said["outcome"] == {"not_now": "dismissed", "keep_open": "held"}.get(word, word)
        reasons.clear()
        for key in ("late", "first") if waits else ("late",):
            with pytest.raises(ValueError, match="thread_revision_conflict|thread_kept_open"):
                await send(h, tap(card, key=key))
        assert await send(h, answer, phone) == said  # The answer was lost on its way back and is sent again.
        assert (await show(h))["state"] == "open"
        now = (await state(h)).get("proposal")
        assert bool(now) == (word == "not_now")
        if now:  # What the operator put aside can still be approved, from the card as it stands now.
            assert (await send(h, tap(now, key="now")))["outcome"] == "closed"


@pytest.mark.asyncio
async def test_one_deferred_return_and_expired_suggestion(tmp_path):
    async with live(tmp_path, preview=False) as h:
        future = tags.timestamp(datetime.now(timezone.utc) + timedelta(days=1))
        proposal = {"kind": "defer", "reason": "Wait for stock", "due_at": future}
        with pytest.raises(ValueError):
            await suggest(h, dict(proposal, due_at="2010-01-01T00:00:00Z"))
        alternative = tags.timestamp(datetime.now(timezone.utc) + timedelta(days=2))
        earlier = await suggest(h, dict(proposal, due_at=alternative))
        assert (await send(h, tap(earlier, "not_now", key="postpone")))["outcome"] == "dismissed"
        hidden = (await state(h))["proposal"]
        assert hidden["dismissed"]
        card = await suggest(h, proposal)
        assert card["due_at"] == future and not card["dismissed"]
        assert card["revision"] != hidden["revision"]
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await send(h, tap(hidden, key="old-date"))
        assert (await send(h, tap(card)))["outcome"] == "deferred"
        assert (await show(h))["return"]["due_at"] == future

        def consume(c):
            with c:
                c.execute("BEGIN IMMEDIATE")
                return [rolling.lifecycle.due(c, h.ledger.composite_stream, future) for _ in range(2)]

        first, second = await h.store.submit(consume)
        assert [item["thread_id"] for item in first] == [h.thread] and not second
        assert (await show(h))["state"] == "open"


@pytest.mark.asyncio
async def test_merge_requires_same_destination_facts_and_both_guards(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        target = (await command(h, "open", caller=h.desk, title="Trail maps"))["thread_id"]
        await reviewed(h, h.desk, identity=target)
        preview = await command(h, "merge.preview", h.thread, caller=h.desk, survivor_id=target)
        proposal = {"kind": "merge", "reason": "Same trail maps", "survivor_id": target,
                    "expected_survivor_revision": preview["expected_survivor_revision"]}
        card = await suggest(h, proposal)
        assert card["preview"]["survivor_title"] == "Trail maps"
        await reviewed(h, h.desk, identity=target, keep_open=True)
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await send(h, tap(card))
        assert "proposal" not in await state(h)
        await reviewed(h, h.desk, identity=target, keep_open=False)
        # The hold was a word about the target, so the merge has to be looked at again.
        preview = await command(h, "merge.preview", h.thread, caller=h.desk, survivor_id=target)
        card = await suggest(h, proposal | {"expected_survivor_revision": preview["expected_survivor_revision"]})
        h.composite.broadcast.reset_mock()
        monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", h.composite.config.name)
        assert (await send(h, tap(card, key="confirmed")))["outcome"] == "merged"
        assert origin_notices(h) == [dict(type="assistant.thread_origins.changed",
                                          stream_id=h.ledger.composite_stream, affected_thread_id=h.thread)]
        assert (await show(h))["canonical_thread_id"] == target
        h.composite.broadcast.reset_mock()
        assert (await send(h, tap(card, key="confirmed")))["outcome"] == "merged"
        assert origin_notices(h) == [dict(type="assistant.thread_origins.changed",
                                          stream_id=h.ledger.composite_stream, refresh_only=True)]


async def review_notices(h):
    return await h.store.read_feature(lambda c: [dict(row) for row in c.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind=? ORDER BY rowid", (events.NOTICE,))])


async def read_job(h):
    return await h.store.read_feature(lambda c: dict(events.job(c, h.thread)))


@pytest.mark.asyncio
async def test_current_desk_registers_show_first_before_any_placement(tmp_path):
    async with live(tmp_path) as h:
        with pytest.raises(ValueError, match="thread_show_first_source_required"):
            await reviewed(h, h.desk, show_first_message_id="not-an-input")
        await reviewed(h, h.desk, show_first_message_id="preview")
        status = await command(h, "status", h.thread, caller=h.desk)
        assert status["review"] is None
        assert "proposal" not in await state(h)
        assert (await cleanup(h, h.desk))["wait_code"] == "thread_show_first"
        waits = await reviewed(h, h.desk, review=FINISH)
        assert (waits["outcome"], waits["wait_code"]) == ("waiting", "thread_show_first")
        assert (await suggest(h))["kind"] == "close"


@pytest.mark.asyncio
async def test_preview_is_desk_only_and_seeds_exact_membership_once(tmp_path):
    async with live(tmp_path, preview=False, active=False) as h:
        with pytest.raises(ValueError, match="unauthorized"):
            await command(h, "due", preview=True)
        assert not h.plan["enabled"] and h.thread in h.plan["open_ids"]
        new = (await command(h, "open", caller=h.desk, title="Second"))["thread_id"]
        with pytest.raises(ValueError, match="thread_review_preview_changed"):
            await enable(h, h.plan)
        plan = await command(h, "due", caller=h.desk, preview=True)
        assert not plan["enabled"] and new in plan["open_ids"]
        assert (await enable(h, plan))["reconciled"] == plan["open_count"]
        after = await command(h, "due", caller=h.desk, preview=True)
        assert after["enabled"] and after["digest"] == plan["digest"]
        before = await read_job(h)
        await enable(h, plan)
        assert await read_job(h) == before
        with pytest.raises(ValueError, match="thread_review_disable_first"):
            await switch(h, tags.CLOSE_CHECK, "off")
        await switch(h, tags.ROLLING, "off")
        assert "rolling" not in await show(h)


@pytest.mark.asyncio
async def test_home_cutover_reserves_both_dispatches_through_exact_final(tmp_path):
    async with live(tmp_path, preview=False, active=False) as h:
        def openings(c):
            with c:
                for dispatch, identity in (("linked", h.thread), ("unbound", None)):
                    c.execute("""INSERT INTO v2_home_discussions
                        (stream_id,input_id,thread_id,send_key,dispatch_id,mode) VALUES (?,?,?,?,?,'enforce')""",
                        (h.ledger.composite_stream, "input-" + dispatch, identity, "send-" + dispatch, dispatch))
        await h.store.submit(openings)
        plan = await command(h, "due", caller=h.desk, preview=True)
        assert (plan["home_count"], plan["unbound_count"]) == (2, 1)
        await enable(h, plan)
        await input_source(h, "owe", "Unfiled")
        await answered(h)
        await turn(h, "other native final")
        await events.drain(h.ledger)
        due = await command(h, "due", caller=h.desk)
        assert set(due["home_dispatch_ids"]) == {"linked", "unbound"}
        assert h.thread not in {item["thread_id"] for item in due["threads"] + due["unknown"]}
        assert not await notice_rows(h) and not await review_notices(h)
        with pytest.raises(ValueError, match="home_discussion_answer_required"):
            await command(h, "lead.clear", h.thread, caller=h.desk)
        def settle_home(c):
            with c:
                c.execute("UPDATE v2_home_discussions SET completed_at=? WHERE dispatch_id='linked'", (tags.timestamp(),))
        await h.store.submit(settle_home)
        due = await command(h, "due", caller=h.desk)
        assert due["home_dispatch_ids"] == ["unbound"]
        assert any(item["thread_id"] == h.thread for item in due["threads"])


@pytest.mark.asyncio
async def test_deadline_only_and_unchanged_placement_stays_settled(tmp_path):
    async with live(tmp_path, preview=False) as h:
        now = datetime.now(timezone.utc)
        later = now + timedelta(days=30)
        await reviewed(h, h.desk, next_check=tags.timestamp(later))
        await events.drain(h.ledger, now + timedelta(days=15))
        assert not (await read_job(h))["reason"]
        assert all(item["thread_id"] != h.thread for item in (await command(h, "due", caller=h.desk))["threads"])
        assert not await review_notices(h)
        await events.drain(h.ledger, later)
        await events.drain(h.ledger, later + timedelta(days=90))
        notice, = await review_notices(h)
        assert json.loads(notice["metadata"])["review"] == "deadline"
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Planner owns the next step."})
        await events.drain(h.ledger, later + timedelta(days=180))
        assert not (await read_job(h))["reason"] and len(await review_notices(h)) == 1


@pytest.mark.asyncio
async def test_failed_read_backs_off_without_starving_next_thread(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        # The operator-opened fixture predates the public thread and lacks a
        # proved origin. Its own retry must stay visible and fail closed.
        unproved, = [key for key in h.plan["open_ids"] if key != h.thread]
        now = datetime.now(timezone.utc)
        await events.drain(h.ledger, now)
        due = await command(h, "due", caller=h.desk)
        assert unproved in {item["thread_id"] for item in due["unknown"]}
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await command(h, "finish", unproved, caller=h.desk)
        assert (await command(h, "show", unproved, caller=h.desk))["state"] == "open"
        # Move that job into its 60-second backoff before the independent
        # 30-second retry below. No hidden job or skipped queue entry.
        now += timedelta(seconds=31)
        await events.drain(h.ledger, now)
        prior = await h.store.read_feature(lambda c: dict(events.job(c, unproved)))
        assert prior["failures"] == 2 and tags.instant(prior["retry_at"]) == now + timedelta(seconds=60)
        other = (await command(h, "open", caller=h.desk, title="Still due"))["thread_id"]
        await reviewed(h, h.desk)
        original = events.evaluate
        visits = []
        def fail_one(c, ledger, row, now):
            visits.append(row["thread_id"])
            if row["thread_id"] == h.thread:
                raise ValueError("thread_ledger_source_unavailable")
            return original(c, ledger, row, now)
        monkeypatch.setattr(events, "PAGE", 1)
        monkeypatch.setattr(events, "evaluate", fail_one)
        for _ in range(3):
            await events.drain(h.ledger, now)
        assert visits == [h.thread, other]
        assert (await read_job(h))["failures"] == 1
        await events.drain(h.ledger, now + timedelta(seconds=31))
        assert visits == [h.thread, other, h.thread]
        assert (await read_job(h))["failures"] == 2
        assert unproved in {item["thread_id"] for item in (await command(h, "due", caller=h.desk))["unknown"]}


@pytest.mark.asyncio
async def test_omissions_bundle_wait_for_proof_and_a_later_genuine_turn(tmp_path):
    async with live(tmp_path, preview=False) as h:
        for key in ("a", "b"):
            await input_source(h, key, "Second opinion")
        await turn(h, "first")
        notice, = await notice_rows(h)
        await turn(h, "reminder", "TELL", reminder(h, notice))
        await events.drain(h.ledger)
        assert not await review_notices(h)
        await turn(h, "later")
        await events.drain(h.ledger)
        await events.drain(h.ledger)
        assert set(await missed_items(h, h.desk)) == {"a", "b"}
        escalated, = await review_notices(h)
        assert json.loads(escalated["metadata"])["review"] == "missed"


@pytest.mark.asyncio
async def test_missing_card_is_a_private_obligation_until_actual_ask(tmp_path):
    async with live(tmp_path, preview=False) as h:
        for _ in range(2):
            await reviewed(h, h.desk, review={"kind": "question", "reason": "Pick one destination."})
            await events.drain(h.ledger)
        notice, = await review_notices(h)
        assert notice["recipient_stream_id"] == h.source[0]
        assert ("Reuse an existing question card. Route a missing decision once through the desk "
                "or authorized question holder. Pick one destination.") in notice["body"]
        assert "prompt ask" not in notice["body"]
        assert await state(h) == {"question_ids": []}
        h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "choose", "dedup_key": "choose", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Where?", "body": "Choose a place.",
            "response_mode": "free_text"})
        await reviewed(h, h.desk)
        assert (await read_job(h))["question_needed"] is None
        assert (await state(h))["question_ids"] == ["choose"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,reason", [
    ({"review": CLOSE, "keep_open": True},
     "A review cannot be sent together with a change to the hold. Send them one after the other."),
    ({"review": CLOSE, "keep_open_until": "2099-01-01T00:00:00Z"},
     "A review cannot be sent together with a change to the hold. Send them one after the other."),
    ({"review": CLOSE, "keep_open": False},
     "A review cannot be sent together with a change to the hold. Send them one after the other."),
    ({"review": "private text"}, "Supply one review object with kind and reason."),
    ({"review": {"reason": "private text"}}, "The review is missing kind."),
    ({"review": {"kind": "private text", "reason": "private reason"}},
     "Choose a review kind from close, defer, finish, merge, open, question."),
    ({"review": {"kind": "merge", "private key": "private text"}},
     "The merge review is missing expected_survivor_revision, reason, survivor_id. "
     "The review has fields that are not allowed."),
    ({"review": {"kind": "defer", "reason": "private reason"}}, "The defer review is missing due_at."),
    ({"review": dict(CLOSE, due_at="private date", return_event="private text")},
     "The close review does not allow due_at, return_event."),
    ({"review": {**CLOSE, 1: "private text", "due_at": "private date"}},
     "The close review does not allow due_at. The review has fields that are not allowed."),
    ({"show_first_message_id": "private ID", "private key": "private text"},
     "The review has fields that are not allowed."),
    ({"show_first_message_id": "private ID", 1: "private text", "keep_open": False},
     "Do not combine show_first_message_id with keep_open. The review has fields that are not allowed."),
    ({"show_first_message_id": None}, "Supply a message ID for show_first_message_id."),
    ({"show_first_message_id": "private ID", "review": CLOSE, "places": [{"id": "private place"}]},
     "Do not combine show_first_message_id with places, review."),
])
async def test_wire_explains_invalid_desk_placement(tmp_path, fields, reason):
    from sessions import VerbError
    async with live(tmp_path) as h:
        seen = await command(h, "status", h.thread, caller=h.desk)
        action = "thread_ledger.thread.place"
        handler = h.ledger.wire_handlers()[action]
        message = dict(type=action, thread_id=h.thread, _auth_context=h.desk, places=[],
                       expected_revision=seen["revision"], filing_position=seen["filing_position"])
        with pytest.raises(VerbError) as error:
            await handler(message | fields)
        assert error.value.code == "thread_review_invalid"
        assert str(error.value) == "thread_review_invalid: " + reason


@pytest.mark.asyncio
async def test_wire_rejects_ambiguous_choices_and_preserves_authorized_reads(tmp_path):
    from sessions import VerbError
    async with live(tmp_path) as h:
        card = await suggest(h)
        assert "rolling" not in await command(h, "show", h.thread, caller=h.desk, include_context=True)
        assert "rolling" not in await command(h, "show", h.thread, caller=auth(h.source), include_context=True)
        action = "thread_ledger." + rolling.ANSWER
        handler = h.ledger.wire_handlers()[action]
        message = dict(type=action, thread_id=h.thread, _auth_context=OPERATOR, **tap(card, "not_now"))
        for fields in ({"selections": "approve"}, {"selections": ["approve", "not_now"]},
                       {"text": "Skipped by operator"}, {"note": "Only after shipping"}, {"release_hold": True}):
            with pytest.raises(VerbError):
                await handler(dict(message, **fields))
        result = await handler(message)
        assert result == dict(type=action + ".ok", thread_id=h.thread, request_id="tap", outcome="dismissed")
        with pytest.raises(VerbError):
            await handler(dict(message, request_id="different"))


@pytest.mark.asyncio
async def test_a_preview_without_a_card_is_due_for_the_desk(tmp_path):
    """The operator asked to see the result first. Nobody else notices when they have nothing to answer."""
    async def listed(desk):
        return [item["reason"] for item in (await command(h, "due", caller=desk))["threads"] if item["thread_id"] == h.thread]

    async with live(tmp_path) as h:
        await suggest(h)
        await events.drain(h.ledger)
        assert await listed(h.desk) == []  # The operator has the card.
        h.desk = await rotate(h)
        assert "proposal" not in await state(h)
        assert await listed(h.desk) == ["show_first"]
        card = await suggest(h)
        await events.drain(h.ledger)
        assert await listed(h.desk) == []
        assert (await send(h, tap(card, "keep_open")))["outcome"] == "held"
        await reviewed(h, h.desk)
        await events.drain(h.ledger)
        assert await listed(h.desk) == []  # Their word is to keep it open.
