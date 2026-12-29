"""An operator merge preserves the desk's original filing and no other write access."""
from contextlib import asynccontextmanager, closing
import json

import pytest

import thread_duties as duties
import thread_tags as tags
from test_thread_desk_finish_guards import add_promise, add_reply_duty
from test_thread_lead_moves import auth, seat
from test_thread_points import index, spec, untag
from test_thread_post_wire import daemon
from test_thread_registry import OPERATOR, command, tag
from test_thread_review import answered
from test_thread_review_default import restart
from test_thread_status import input_source, public_thread, update
from thread_items import commands, items, shown

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("virtual_submission_clock")]


@asynccontextmanager
async def original(tmp_path):
    async with daemon(tmp_path) as h:
        h.desk = await public_thread(h)
        await index(h)
        h.goal = await input_source(h, "goal")
        h.objective = dict(kind="objective", text="Original", source=h.goal)
        h.other = (await command(h, "open", caller=h.desk, title="Survivor"))["thread_id"]
        yield h


async def finish(h, *facts):
    await answered(h)
    if facts:
        await update(h, "start", list(facts))
    await command(h, "finish", h.thread, caller=h.desk)
    return (await items(h))["file"]


async def preview(h, action="merge"):
    plan = await command(h, action + ".preview", h.thread, survivor_id=h.other)
    return dict(survivor_id=h.other, request_id=f"{action}-{h.thread}", reason="Same topic",
                expected_revision=plan["expected_revision"], expected_survivor_revision=plan["expected_survivor_revision"])


async def combine(h, action="merge"):
    return await command(h, action, h.thread, **await preview(h, action))


async def save(h, key, *changes):
    return await update(h, key, list(changes), caller=h.desk)


async def status(h, thread=None):
    return await command(h, "status", thread or h.thread, caller=h.desk)


def mark(source):
    return dict(kind="mark", classification="query", source=source)


@pytest.mark.parametrize("change,error", [
    ("audience", "thread_public_append_unauthorized"), ("proof", "thread_revision_conflict|thread_ledger_source_unavailable"),
    ("revision", "thread_revision_conflict"), ("commitment", "thread_commitment_pending|thread_revision_conflict"),
    ("off", "thread_ledger_source_unavailable")])
async def test_commit_rechecks_both_threads(tmp_path, change, error):
    async with original(tmp_path) as h:
        filing = await finish(h)
        args = await preview(h)
        if change == "audience":
            h.ledger.public_append_standing_checker = lambda conn, key: key == h.thread
        elif change == "proof":
            await untag(h, "goal")
        elif change == "revision":
            args["expected_survivor_revision"] = "stale"
        elif change == "commitment":
            await h.composite.owed.request("open", dict(label="A promise", message_id="goal"), h.desk)
        else:
            await h.store.put(tags.CLOSE_CHECK, "off")
        with pytest.raises(ValueError, match=error):
            await command(h, "merge", h.thread, **args)
        assert (await command(h, "show", h.thread))["merged_into"] is None
        assert (await items(h))["file"] == filing


@pytest.mark.parametrize("block", ["promise", "reply", "shared pending", "shared saved", "shared owed"])
async def test_only_the_original_filing_is_exempt(tmp_path, block):
    async with original(tmp_path) as h:
        filing = await finish(h)
        assert json.loads(filing["source_ids"]) == ["goal"]
        if block == "promise":
            await add_promise(h)
            error = "thread_promise_pending"
        elif block == "reply":
            origin, h.thread = h.thread, h.other
            h.source = await seat(h, "survivor")
            await command(h, "lead.set", h.other, stream=h.source[0])
            await add_reply_duty(h)
            h.thread = origin
            error = "thread_pending_reply"
        else:
            await tag(h, "goal", h.other)
            error = "thread_close_unsettled.*goal"
            if block != "shared pending":
                await command(h, "update", h.other, caller=h.desk, key="saved", changes=[mark(h.goal)])
            if block == "shared owed":
                await h.composite.owed.request("open", dict(label="Other work", message_id="goal"), h.desk)
                error = "thread_commitment_pending"
        if block == "shared saved":
            assert (await combine(h))["merged_into"] == h.other
        else:
            with pytest.raises(ValueError, match=error):
                await combine(h)
        assert (await items(h))["file"] == filing


async def test_only_the_bound_desk_can_finish_this_filing(tmp_path):
    async with original(tmp_path) as h:
        filing = await finish(h)
        with pytest.raises(ValueError, match="thread_commitment_pending"):
            await command(h, "merge.preview", h.thread, caller=h.desk, survivor_id=h.other)
        await combine(h)
        for who in (None, dict(h.desk, session_generation="stale")):
            with pytest.raises(ValueError, match="unauthorized"):
                await update(h, "wrong", [h.objective], caller=who)
        with pytest.raises(ValueError, match="unauthorized"):
            await save(h, "mixed", h.objective, dict(kind="progress", outcome="Override"))
        for identity in (h.thread, h.other):
            assert (await status(h, identity))["current"]["objective"] is None
        assert (await combine(h, "merge.undo"))["merged_into"] is None
        assert (await items(h))["file"] == filing
        await save(h, "original", h.objective)
        await duties.reconcile(h.ledger)
        assert not await items(h)


async def test_recheck_visibility_before_closing_filing(tmp_path, monkeypatch):
    async with original(tmp_path) as h:
        filing = await finish(h)
        await combine(h)
        await save(h, "save", h.objective)
        original_read = h.store.read_history

        async def between(look):
            result = await original_read(look)
            monkeypatch.setattr(h.store, "read_history", original_read)
            await untag(h, "goal")
            return result

        monkeypatch.setattr(h.store, "read_history", between)
        await duties.reconcile(h.ledger)
        assert h.store.read_history == original_read and (await items(h))["file"] == filing


async def test_missing_audience_blocks_writes_settlement_and_replay(tmp_path):
    async with original(tmp_path) as h:
        filing = await finish(h)
        await combine(h)
        for attempt in range(2):
            h.ledger.public_append_standing_checker = lambda conn, key: key == h.other
            with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
                await save(h, "save", h.objective)
            await duties.reconcile(h.ledger)
            assert (await items(h))["file"] == filing
            h.ledger.public_append_standing_checker = lambda conn, key: False
            if not attempt:
                receipt = await save(h, "save", h.objective)
        await duties.reconcile(h.ledger)
        assert not await items(h)
        assert await save(h, "save", h.objective) == receipt


@pytest.mark.parametrize("mode", ["another merge", "lost tag", "undo"])
async def test_recheck_previous_filing_and_preserve_receipt(tmp_path, mode):
    async with original(tmp_path) as h:
        filing = await finish(h)
        await combine(h)
        if mode != "undo":
            if mode == "lost tag":
                await untag(h, "goal")
            origin = h.thread
            h.thread = (await command(h, "open", caller=h.desk, title="Another"))["thread_id"]
            if mode == "lost tag":
                with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
                    await preview(h)
                assert (await items(h))["file"] == filing
                return
            await combine(h)
            h.thread = origin
        assert (await items(h))["file"] == filing
        receipt = await save(h, "save", h.objective)
        await duties.reconcile(h.ledger)
        assert not await items(h)
        assert await save(h, "save", h.objective) == receipt
        with pytest.raises(ValueError, match="unauthorized"):
            await save(h, "new", h.objective)
        with pytest.raises(ValueError, match="unauthorized"):
            await save(h, "save", mark(h.goal))
        if mode == "undo":
            await combine(h, "merge.undo")
            assert not await items(h)


@pytest.mark.parametrize("when", ["merged", "before", "replaced"])
async def test_counted_points_require_a_home_across_restart(tmp_path, when):
    async with original(tmp_path) as h:
        choice = await input_source(h, "choice")
        decision = dict(kind="decision", choice="Blue", source=choice)
        if when == "replaced":
            original_row = await finish(h, h.objective, decision)
            assert json.loads(original_row["source_ids"]) == ["P2"]
            decision = dict(kind="decision", choice="Green", source=h.goal, supersedes=2)
        else:
            original_row = await finish(h, h.objective)
        if when != "merged":
            result = await save(h, "partial", decision)
            await duties.reconcile(h.ledger)
            assert (await items(h))["file"] == original_row
        await combine(h)
        await restart(h)
        if when == "merged":
            with pytest.raises(ValueError, match="thread_point_home_required"):
                await save(h, "partial", decision)
            await duties.reconcile(h.ledger)
            assert (await items(h))["file"] == original_row
            change = dict(decision, home=spec())
        else:
            change = dict(kind="filing", point=result["points"][0]["point"], home=spec())
        saved = await save(h, "end", change)
        await duties.reconcile(h.ledger)
        assert not await items(h)
        assert await save(h, "end", change) == saved


@pytest.mark.parametrize("kind", ["check", "objective"])
async def test_pending_input_cannot_replace_another_fact(tmp_path, kind):
    async with original(tmp_path) as h:
        pending = await input_source(h, "pending")
        await finish(h, h.objective, dict(kind="check", check_id="one", text="Keep this", state="met", source=h.goal))
        await combine(h)
        change = dict(kind=kind, text="Something else", source=pending)
        if kind == "check":
            change.update(check_id="one", state="open", home=spec())
        with pytest.raises(ValueError, match="unauthorized"):
            await save(h, "replace", change)
        result = await status(h)
        assert result["current"]["objective"]["text"] == "Original"
        assert result["current"]["checks"][0]["text"] == "Keep this" and result["pending"]


async def test_partial_filing_from_the_list_uses_original_ids(tmp_path):
    async with original(tmp_path) as h:
        choice, extra = [await input_source(h, name) for name in ("choice", "extra")]
        row = await finish(h, h.objective, dict(kind="decision", choice="Blue", source=h.goal))
        assert set(json.loads(row["source_ids"])) == {"choice", "extra", "P2"}
        await combine(h)
        read, write = commands((await shown(h, h.desk))["file"]["command"])
        assert read.thread_id == write.thread_id == h.thread and write.key
        result = await status(h)
        assert {m["source"]["subject_id"] for m in result["pending"]} == {"choice", "extra"}
        assert [p["point"] for p in result["open_points"]] == [2]
        assert not (await status(h, h.other))["pending"]
        batch = [dict(kind="filing", point=2, home=spec()), mark(choice)]
        first = await save(h, write.key, *batch)
        await h.composite.owed.tick()
        assert (await items(h))["file"] == row
        result = await status(h)
        assert [m["source"]["subject_id"] for m in result["pending"]] == ["extra"] and not result["open_points"]
        with pytest.raises(ValueError, match="unauthorized"):
            await save(h, "repeat", *batch)
        await save(h, "final", dict(kind="decision", choice="Green", source=extra, home=spec()))
        await h.composite.owed.tick()
        assert not await items(h)
        assert (await items(h, "closed"))["file"]["owed_id"] == row["owed_id"]
        assert await save(h, write.key, *batch) == first
        with pytest.raises(ValueError, match="unauthorized"):
            await update(h, write.key, batch, caller=dict(h.desk, session_generation="stale"))
        await combine(h, "merge.undo")
        assert await save(h, write.key, *batch) == first and not (await status(h))["pending"]


async def test_rolling_review_keeps_the_survivors_own_checks(tmp_path):
    from test_thread_rolling import live
    from test_thread_finish import finish as close

    async with live(tmp_path, preview=False) as h:
        source = await input_source(h, "pending")
        await answered(h)
        await close(h, h.thread, h.desk)
        origin = h.thread
        h.thread = h.other = (await command(h, "open", caller=h.desk, title="Survivor"))["thread_id"]
        extra = await input_source(h, "separate")
        await answered(h)
        h.thread = origin
        with pytest.raises(ValueError, match="thread_close_unsettled.*separate"):
            await combine(h)
        await command(h, "update", h.other, caller=h.desk, key="handled", changes=[mark(extra)])
        await combine(h)
        await save(h, "saved", mark(source))
        await duties.reconcile(h.ledger)
        assert not await items(h)


@pytest.mark.parametrize("kind", ["design", "report"])
async def test_decision_without_counted_point_needs_no_home(tmp_path, monkeypatch, kind):
    from ledger import Ledger
    from notify import NotificationStore
    import test_thread_milestones as milestone

    async with original(tmp_path) as h:
        h.ledger.questions_path = str(tmp_path / "design.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            if kind == "design":
                monkeypatch.setattr(milestone, "STAMP", tags.timestamp())
                h.gen = {milestone.SENDER: h.source[1]}
                await milestone.seed_design(h, db, h.thread, qid="approved", producer=h.source[0],
                                            answer={**milestone.DIRECT, "selections": ["approve"]})
            else:
                h.server.ledger = Ledger(h.store, sessions=h.server.sessions, comms=h.server.comms)
                report = dict(type="report", from_stream_id=h.source[0], report_id="approved", msg_id=0, status="done",
                              summary="The work has finished", findings=[], no_findings=True, reason="fixture",
                              next_action="continue", _auth_context=auth(h.source))
                assert (await h.server._on_report(report))["durability_ack"]
                await h.ledger.request("tag.add", {"subject": "report:approved", "stream": h.source[0],
                                                   "tag": "thread:" + h.thread}, OPERATOR)
            row = await finish(h, h.objective)
            assert json.loads(row["source_ids"]) == ["approved"]
            await combine(h)
            pending, = (await status(h))["pending"]
            source = {k: v for k, v in pending["source"].items() if k != "happened_at"}
            decision = dict(kind="decision", choice="Approved", source=source)
            saved = await save(h, "approved", decision)
            assert not saved["points"]
            await h.composite.owed.tick()
            assert "file" not in await items(h)
            assert await save(h, "approved", decision) == saved


@pytest.mark.parametrize("filed_when", ["before_finish", "after_finish"])
async def test_rolling_merge_needs_no_placement_on_finished_source(tmp_path, filed_when):
    from test_thread_finish import finish as close
    from test_thread_rolling import live

    async with live(tmp_path, preview=False) as h:
        source = await input_source(h, "choice")
        decision = dict(kind="decision", choice="Blue", source=source, home=spec())
        if filed_when == "before_finish":
            await update(h, "lead-choice", [decision])
            await input_source(h, "later")
        await answered(h)
        await close(h, h.thread, h.desk)
        filing = (await items(h))["file"]
        if filed_when == "after_finish":
            await save(h, "desk-choice", decision)
            await duties.reconcile(h.ledger)
            assert not await items(h)
        h.other = (await command(h, "open", caller=h.desk, title="Survivor"))["thread_id"]
        assert (await combine(h))["merged_into"] == h.other
        if filed_when == "before_finish":
            assert (await items(h))["file"] == filing
