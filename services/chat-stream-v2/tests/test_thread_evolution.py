"""Integration cases crossing the ledger, session lifecycle and question store."""

import asyncio
from types import SimpleNamespace

import pytest

from test_thread_brief import OPERATOR
from test_thread_filing import run_with_questions, seed_question, set_stored_answer
from test_thread_lead_delivery import setup
from test_thread_publish_tags import run
from test_thread_registry import command, configure, enable_evolution, opened, tag, timeline


async def decide(h, action, identity, key, **args):
    item = await command(h, "show", identity)
    return await command(h, action, identity, expected_revision=item["revision"], reason="Operator decision",
                         request_id=key, **args)


def test_new_question_while_retiring_keeps_its_lead(tmp_path):
    async def body(h, db):
        await setup(h)
        await enable_evolution(h)
        lock = asyncio.Lock()
        requested = asyncio.Event()

        def producer_lock(host, name):
            assert host + ":" + name == h.lead["stream_id"]
            requested.set()
            return lock

        h.ledger.server = SimpleNamespace(sessions=SimpleNamespace(
            split=lambda sid: sid.split(":", 1), _lifecycle_lock=producer_lock))
        initial = await command(h, "show", h.thread)
        async with lock:
            task = asyncio.create_task(decide(h, "retire", h.thread, "first"))
            await asyncio.wait_for(requested.wait(), 2)
            seed_question(db, "q-competing", producer=h.lead["stream_id"])
        with pytest.raises(ValueError, match="thread_question_pending"):
            await task
        assert await command(h, "show", h.thread) == initial
        set_stored_answer(db, "q-competing", {"text": "Proceed"})
        retired = await decide(h, "retire", h.thread, "second")
        assert retired["state"] == "finished" and retired["lead"] is None
    run_with_questions(tmp_path, body)


def test_merge_both_links_then_undo_keeps_new_activity(tmp_path):
    async def body(h):
        await configure(h)
        await enable_evolution(h)
        first = await opened(h, "First")
        second = await opened(h, "Second")
        for name, identity in (("a", first), ("b", second)):
            await h.route(name)
            await tag(h, name, identity)
        async def combine(action):
            target = await command(h, "show", second)
            await decide(h, action, first, action, survivor_id=second, expected_survivor_revision=target["revision"])
        async def messages(identity):
            return {e["subject_id"] for e in await timeline(h, identity) if e["subject_kind"] == "operator_message"}
        await combine("merge")
        assert await messages(second) == await messages(first) == {"a", "b"}
        await h.route("c")
        await tag(h, "c", first)
        await combine("merge.undo")
        assert await messages(first) == {"a"}
        assert await messages(second) == {"b", "c"}
    run(tmp_path, body)


def test_due_reopens_once_with_new_writes_disabled(tmp_path):
    from test_thread_publish_tags import prepare_ledger
    from thread_reply_duty import return_due

    async def body(h):
        await configure(h)
        await enable_evolution(h)
        tid = await opened(h, "Deferred work")
        parked = await decide(h, "defer", tid, "date", due_at="2000-01-01T00:00:00Z")
        await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
        with pytest.raises(ValueError, match="thread_evolution_disabled"):
            await decide(h, "retire", tid, "no")
        await prepare_ledger(h)
        review = await command(h, "review")
        assert review == await command(h, "review")
        assert review["due_returns"][0]["return_id"] == parked["return"]["return_id"]
        assert (await command(h, "show", tid))["state"] == "parked"
        await asyncio.gather(return_due(h.composite), return_due(h.composite))
        assert (await command(h, "show", tid))["state"] == "open"
        assert not (await command(h, "review"))["due_returns"]
        assert [e["detail"] for e in await timeline(h, tid)] == ["reopened", "parked", "opened"]
    run(tmp_path, body)
