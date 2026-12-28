"""Private desk triage and one protected note per choice."""
import asyncio
from contextlib import suppress
import uuid

import pytest

import thread_tags
from sessions import VerbError
from test_review_findings import (B, C, ask, fd_harness, history, home, invoke, observation,
                                  prior_output, publication_counts, public_review)
from test_thread_registry import OPERATOR


def test_late_triage_independent_questions_and_handoff(tmp_path, monkeypatch):
    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, _ = await public_review(h)
                target = await home(h)
                before = await publication_counts(h)
                await observation(h, rid, items=[])
                run = await observation(h, rid, items=[
                    dict(key=k, summary=k, evidence="internal " + k) for k in ("routine", "first", "second")])
                listing = await invoke(h, rid)
                assert not listing["pending"]
                assert (await invoke(h, rid, "publish", run=run))["type"].endswith(".error")
                assert await publication_counts(h) == before
                await h.write_fixture("UPDATE review_runs SET started='2000-01-01T00:00:00Z'")
                items = {i["summary"]:i for i in listing["findings"]}
                first, second = ask(items["first"]), ask(items["second"], "Use the corrected count?", 2)
                sent = await invoke(h, rid, "publish", **first)
                assert sent.get("event_id"), sent
                assert sent["thread_id"] == target
                assert (await invoke(h, rid, "publish", **dict(first, question="Another?")))["type"].endswith(".error")

                async def interrupted(*args, **kwargs):
                    raise ValueError("interrupted before commit")

                with monkeypatch.context() as patch:
                    patch.setattr(h.composite, "publish", interrupted)
                    assert (await invoke(h, rid, "publish", **second))["type"].endswith(".error")
                pending, = (await invoke(h, rid))["pending"]
                assert pending["finding"] == second["finding"]
                # The publication committed but the caller lost the receipt.
                await h.write_fixture("UPDATE review_questions SET receipt=NULL,recorded=NULL")
                await h.surface.initialize_reviews()
                await h.bind(B, C)
                key = first["finding"]
                assert (await invoke(h, rid, finding=key))["error_code"] == "not_authorized"
                assert (await invoke(h, rid, "dismiss", finding=key, revision=1, evidence="old",
                                     reason="old"))["error_code"] == "not_authorized"
                assert (await invoke(h, rid, "publish", **first))["error_code"] == "not_authorized"
                retry = await invoke(h, rid, "publish", C, **first)
                assert retry["event_id"] == sent["event_id"]
                assert (await invoke(h, rid, "publish", C, finding=second["finding"],
                                     revision=second["revision"]))["event_id"] != sent["event_id"]
                assert (await publication_counts(h))[:3] == (before[0], before[1] + 2, before[2] + 2)
                rows = await h.store.read_feature(lambda c: [tuple(r) for r in c.execute(
                    "SELECT due,receipt,message FROM review_questions ORDER BY due")])
                assert [r[0] for r in rows] == [first["due"], second["due"]]
                assert all(r[1] and "routine" not in r[2] and "internal" not in r[2] for r in rows)
                assert (await invoke(h, rid, "history", C))["runs"][0]["state"] == "completed"
            finally:
                await h.composite.stop()
    asyncio.run(go())


@pytest.mark.parametrize("race", ["dismiss", "answer", "desk", "grant", "binding", "audience", "cutoff", "enrollment", "paused"])
def test_question_revalidates_at_insert(tmp_path, monkeypatch, race):
    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                await home(h)
                await observation(h, rid)
                item, = (await invoke(h, rid))["findings"]
                data = ask(item)
                before = await publication_counts(h)
                commit = h.store.commit_attachment_publication
                hit = []

                async def intervene(*args):
                    hit.append(True)
                    if race == "dismiss":
                        assert (await change("dismiss", finding=item["finding"], revision=1,
                                             reason="obsolete", evidence="checked"))["state"] == "dismissed"
                    elif race == "answer":
                        question, = (await change("findings"))["pending"]
                        answer = dict(finding=item["finding"], revision=1, objective="check count", owner="desk",
                                      due=data["due"], evidence="operator decision", approval=question["publication"])
                        with pytest.raises(VerbError):
                            await change("accept", **dict(answer, approval="different choice"))
                        with pytest.raises(VerbError, match="operator decision"):
                            await h.surface.recurring_review(dict(type="schedule.recurring.review",
                                request_id=str(uuid.uuid4()), recurring_id=rid, from_stream_id=B,
                                _auth_context=await h.context(), action="accept", data=answer))
                        assert (await change("accept", **answer))["state"] == "accepted"
                    elif race == "desk":
                        await h.bind(B, C)
                    elif race == "grant":
                        await change("grant", enabled=False, composite=h.composite.config.stream_id, evidence="revoked")
                    elif race == "binding":
                        await h.write_fixture("UPDATE v2_assistant_home_threads SET used=0,canonical=0")
                    elif race == "audience":
                        await h.write_fixture("UPDATE review_scopes SET audience='private'")
                    elif race == "enrollment":
                        await h.write_fixture("UPDATE review_rules SET enabled=0")
                    else:
                        name = thread_tags.LEGACY_CUTOFF if race == "cutoff" else thread_tags.PROTECTED_HOME
                        await h.ledger.request("setting.set", {"name": name, "value": "off"}, OPERATOR)
                    return await commit(*args)

                with monkeypatch.context() as patch:
                    patch.setattr(h.store, "commit_attachment_publication", intervene)
                    reply = await asyncio.wait_for(invoke(h, rid, "publish", **data), 6)
                assert hit and reply["type"].endswith(".error"), reply
                assert (await publication_counts(h))[:3] == before[:3]
                current = C if race == "desk" else B
                pending = (await invoke(h, rid, actor=current))["pending"]
                if race in ("answer", "dismiss"):
                    assert not pending
                    assert (await invoke(h, rid, "publish", **data))["type"].endswith(".error")
                else:
                    assert len(pending) == 1
                    if race == "desk":
                        assert (await invoke(h, rid, "publish", C, **data)).get("event_id")
            finally:
                await h.composite.stop()
    asyncio.run(go())


@pytest.mark.parametrize("batch", [False, True])
def test_historical_choice_needs_operator_release_and_its_own_question(tmp_path, batch):
    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                target = await home(h)
                stream = h.composite.config.stream_id
                if batch:
                    row, item, key, text, event, _ = await prior_output(h, rid, target)
                    await h.write_fixture("""UPDATE review_runs SET state='failed',
                        reason='publication_timeout' WHERE run=?""", (row["run"],))
                else:
                    run = await observation(h, rid)
                    item, = (await invoke(h, rid))["findings"]
                    key, text = "loop-review:" + run, "Review findings [" + item["finding"] + "]"
                    await h.write_fixture("UPDATE review_outputs SET receipt='manual:'||receipt WHERE run=?", (run,))
                await h.write_fixture("UPDATE review_scopes SET granted=1,automated=1,questions_enabled=0")
                await h.surface.initialize_reviews()
                before = await publication_counts(h)
                choice = dict(finding=item["finding"], revision=1)
                answer = dict(choice, objective="check count", owner="desk", due=ask(item)["due"],
                              evidence="operator decision", approval=f"loop-review:{item['finding']}:1")
                # Naming the earlier text cannot stand in for the question.
                with suppress(VerbError):
                    await change("grant", enabled=True, evidence="checked original exchange", composite=stream,
                                 reconcile=dict(choice, prior=dict(key=key, message=text)))
                with pytest.raises(VerbError, match="approval must match"):
                    await change("accept", **answer)
                await change("grant", enabled=True, evidence="new questions", composite=stream)
                assert (await invoke(h, rid, "publish", **ask(item)))["error_code"] == "invalid_transition"
                if batch:
                    original, = (await history(h, rid))["runs"]
                    assert original["reason"] == "publication_timeout" and original["receipt"] == event
                await change("grant", enabled=True, evidence="still to be decided", composite=stream, reconcile=choice)
                with pytest.raises(VerbError, match="already reconciled"):
                    await change("grant", enabled=True, evidence="again", composite=stream, reconcile=choice)
                await h.surface.initialize_reviews()
                scope = (await invoke(h, rid))["scope"]
                assert not scope["granted"] and not scope["automated"]
                assert await publication_counts(h) == before
                assert (await invoke(h, rid, "publish", **ask(item))).get("event_id")
                assert (await publication_counts(h))[:2] == (before[0], before[1] + 1)
                assert (await change("accept", **answer))["state"] == "accepted"
            finally:
                await h.composite.stop()
    asyncio.run(go())


@pytest.mark.parametrize("filed", [True, False])
def test_dismissed_batch_settles_for_retirement(tmp_path, filed):
    from test_recurring_schedule import operator_message

    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                target = await home(h)
                row, item, key, _, event, _ = await prior_output(h, rid, target, filed=filed)
                await h.write_fixture("""UPDATE review_runs SET state='failed',
                    reason='publication_timeout' WHERE run=?""", (row["run"],))
                before = await publication_counts(h)
                await change("dismiss", finding=item["finding"], revision=1, reason="obsolete", evidence="checked")
                await h.surface.recurring_pause(operator_message("schedule.recurring.pause", recurring_id=rid))
                with pytest.raises(VerbError, match="reconcile"):
                    await change("retire")
                await change("grant", enabled=False, evidence="rollback", composite=h.composite.config.stream_id)
                assert not (await invoke(h, rid))["pending"]
                run, = (await history(h, rid))["runs"]
                assert run["state"] == "failed" and run["reason"] == "publication_timeout"
                assert run["receipt"] == (event if filed else "unsent:" + key)
                await change("retire")
                assert await publication_counts(h) == before
            finally:
                await h.composite.stop()
    asyncio.run(go())


def test_reopened_historical_choice_is_asked_once(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                target = await home(h)
                row, item, *_ = await prior_output(h, rid, target)
                await h.write_fixture("""UPDATE review_runs SET state='failed',
                    reason='publication_timeout' WHERE run=?""", (row["run"],))
                key = item["finding"]
                await change("grant", enabled=True, evidence="new questions", composite=h.composite.config.stream_id)
                await change("dismiss", finding=key, revision=1, reason="obsolete", evidence="checked")
                await change("reopen", finding=key, revision=2, evidence="new decision", approval=f"reopen:{key}:2")
                await h.surface.initialize_reviews()
                await h.bind(B, C)
                before = await publication_counts(h)
                reopened, = (await invoke(h, rid, actor=C))["findings"]
                data = ask(reopened)
                sent = await invoke(h, rid, "publish", C, **data)
                assert sent.get("event_id"), sent
                assert (await invoke(h, rid, "publish", C, **data))["event_id"] == sent["event_id"]
                assert (await publication_counts(h))[1] == before[1] + 1
            finally:
                await h.composite.stop()
    asyncio.run(go())


def test_missing_home_leaves_question_pending_until_verified_retry(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                before = await publication_counts(h)
                await observation(h, rid)
                item, = (await invoke(h, rid))["findings"]
                data = ask(item)
                for _ in range(2):
                    assert (await invoke(h, rid, "publish", **data))["type"].endswith(".error")
                pending, = (await invoke(h, rid))["pending"]
                assert pending["target"] is None
                from test_recurring_schedule import operator_message
                with pytest.raises(VerbError, match="reconcile"):
                    await h.surface.recurring_delete(operator_message("schedule.recurring.delete", recurring_id=rid))
                assert (await publication_counts(h))[:3] == before[:3]
                for _ in range(2):
                    await h.surface.reconcile_reviews()
                assert await h.store.read_feature(lambda c: c.execute(
                    "SELECT count(*) FROM v2_outbound_notices WHERE episode_id=?",
                    ("output-" + pending["publication"],)).fetchone()[0]) == 1
                target = await home(h)
                assert (await invoke(h, rid, "publish", **data))["thread_id"] == target
                assert not (await invoke(h, rid))["pending"]
                assert (await history(h, rid))["runs"][-1]["state"] == "completed"
            finally:
                await h.composite.stop()
    asyncio.run(go())


def test_requested_discussion_closes_without_changing_history(tmp_path):
    from test_thread_registry import command, opened
    from test_thread_lifecycle import decision

    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, _ = await public_review(h)
                await home(h)
                await observation(h, rid)
                item, = (await invoke(h, rid))["findings"]
                args = ask(item)
                first = await invoke(h, rid, "publish", **args)
                # Only the ordinary operator workflow owns the discussion.
                discussion = await opened(h, "Discuss finding " + item["finding"])
                await decision(h, "finish", discussion, "agreed", evidence="discussion complete")
                before = await publication_counts(h)
                await observation(h, rid, items=[dict(key="again", summary="unchanged",
                    evidence="new observation", prior=item["finding"])])
                assert (await invoke(h, rid, "publish", **args))["event_id"] == first["event_id"]
                assert (await command(h, "show", discussion))["state"] == "finished"
                assert await publication_counts(h) == before
                assert len((await invoke(h, rid, finding=item["finding"]))["observations"]) == 2
            finally:
                await h.composite.stop()
    asyncio.run(go())


def test_lost_reply_recovers_before_reminder_and_does_not_reauthorize(tmp_path, monkeypatch):
    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                await home(h)
                await observation(h, rid)
                item, = (await invoke(h, rid))["findings"]
                data = ask(item)
                publish = h.composite.publish

                async def lose_reply(*args, **kwargs):
                    await publish(*args, **kwargs)
                    raise ValueError("lost acknowledgement")

                with monkeypatch.context() as patch:
                    patch.setattr(h.composite, "publish", lose_reply)
                    assert (await invoke(h, rid, "publish", **data))["type"].endswith(".error")
                pending, = (await invoke(h, rid))["pending"]
                await h.surface.reconcile_reviews()
                assert not (await invoke(h, rid))["pending"]
                assert not await h.store.read_feature(lambda c: c.execute(
                    "SELECT 1 FROM v2_outbound_notices WHERE episode_id=?",
                    ("output-" + pending["publication"],)).fetchone())
                key = data["finding"]
                await change("dismiss", finding=key, revision=1, reason="withdrawn", evidence="no need")
                with pytest.raises(VerbError):
                    await change("reopen", finding=key, revision=2, evidence="reconsider",
                                 approval=pending["publication"])
                await change("reopen", finding=key, revision=2, evidence="new decision",
                             approval=f"reopen:{key}:2")
                assert (await invoke(h, rid, "publish", **data)).get("event_id")
                assert (await publication_counts(h))[:2] == (1, 1)
            finally:
                await h.composite.stop()
    asyncio.run(go())


def test_retirement_resets_questions_and_never_restores_batches(tmp_path):
    from test_recurring_schedule import operator_message

    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                await home(h)
                await h.surface.recurring_pause(operator_message("schedule.recurring.pause", recurring_id=rid))
                await change("retire")
                stream = h.composite.config.stream_id
                with pytest.raises(VerbError):
                    await change("grant", enabled=True, composite=stream, evidence="stale")
                await change("enroll", position="first", checks=["changes"], evidence="new enrollment",
                             audience="operator", composite=stream)
                await h.surface.recurring_resume(operator_message("schedule.recurring.resume", recurring_id=rid))
                await observation(h, rid)
                info = await invoke(h, rid)
                assert not any(info["scope"][key] for key in ("questions_enabled", "automated", "granted"))
                assert not info["pending"]
                denied = await invoke(h, rid, "publish", **ask(info["findings"][0]))
                assert denied["error_code"] == "not_authorized"
                assert (await publication_counts(h))[:2] == (1, 0)
            finally:
                await h.composite.stop()
    asyncio.run(go())
