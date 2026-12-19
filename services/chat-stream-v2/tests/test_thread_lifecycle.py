"""Lifecycle decisions use the ledger writer, including retry and state replay."""

import pytest

from test_thread_registry import command, configure, enable_evolution, opened, timeline
from test_thread_publish_tags import run


async def decision(h, action, identity, key, **args):
    shown = await command(h, "show", identity)
    return await command(h, action, identity, request_id=key,
                         expected_revision=shown["revision"], reason="Operator decision", **args)


def test_defer_requires_durable_return_and_reopens_once(tmp_path):
    async def body(h):
        await configure(h)
        await enable_evolution(h)
        identity = await opened(h, "Return")
        with pytest.raises(ValueError, match="thread_return_required"):
            await decision(h, "defer", identity, "missing")
        result = await decision(h, "defer", identity, "defer", due_at="2099-01-01T00:00:00Z")
        assert result["state"] == "parked" and result["lead"] is None
        assert result["return"]["due_at"] == "2099-01-01T00:00:00.000000Z"
        import thread_lifecycle
        def tick(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return thread_lifecycle.due(conn, result["stream_id"], now="2099-01-02T00:00:00Z")
        returns = await h.ledger.write(tick)
        assert [item["thread_id"] for item in returns] == [identity]
        assert await h.ledger.write(tick) == []
        shown = await command(h, "show", identity)
        assert shown["state"] == "open" and shown["return"] is None
        assert [row["detail"] for row in await timeline(h, identity)] == ["reopened", "parked", "opened"]
    run(tmp_path, body)


def test_durable_return_change_cancel_and_retire(tmp_path):
    from test_assistant_owed import ASSISTANT, auth
    import thread_lifecycle

    async def body(h):
        await configure(h)
        await enable_evolution(h)
        identity = await opened(h, "Return later")
        first = await command(h, "show", identity)
        original = dict(request_id="first-park", expected_revision=first["revision"],
                        reason="Wait", due_at="2099-01-01T00:00:00Z")
        parked = await command(h, "defer", identity, **original)
        assert await command(h, "defer", identity, **original) == parked
        with pytest.raises(ValueError, match="thread_request_conflict"):
            await command(h, "defer", identity, **(original | {"due_at": "2099-01-02"}))
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await command(h, "defer", identity, **(original | {"request_id": "stale"}))
        with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
            await command(h, "finish", identity, caller=auth(h))
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await command(h, "finish", identity)
        assert await command(h, "show", identity) == parked

        changed = await decision(h, "defer", identity, "changed", due_at="2099-02-01")
        assert changed["return"]["return_id"] != parked["return"]["return_id"]

        async def tick(stamp):
            def write(conn):
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    return thread_lifecycle.due(conn, ASSISTANT, now=stamp)
            return await h.ledger.write(write)

        assert await tick("2099-01-02") == []
        early = await decision(h, "reopen", identity, "early")
        assert early["return"] is None and early["state"] == "open"
        assert await tick("2099-02-02") == []
        assert await command(h, "defer", identity, **original) == early
        await decision(h, "defer", identity, "park-again", due_at="2099-03-01")
        retired = await decision(h, "retire", identity, "retire")
        assert retired["state"] == "finished" and retired["return"] is None
        assert retired["resolution"]["reason"] == "Operator decision"
        assert await tick("2099-03-02") == []
        await decision(h, "reopen", identity, "reopen-retired")
        with pytest.raises(ValueError, match="thread_finish_evidence_required"):
            await decision(h, "finish", identity, "no-evidence")
        finished = await decision(h, "finish", identity, "finish", evidence="receipt:one")
        assert finished["resolution"]["evidence"] == "receipt:one"
    run(tmp_path, body)


def test_return_atomic_interruption_and_restart(tmp_path):
    import asyncio
    import sqlite3

    from store import Store
    from test_assistant_owed import ASSISTANT
    from test_thread_brief import OPERATOR
    import thread_lifecycle
    import thread_registry

    saved = {}

    async def body(h):
        await configure(h)
        await enable_evolution(h)
        identity = await opened(h, "Restart")
        saved["id"] = identity
        before = await command(h, "show", identity)

        def inject(conn):
            conn.execute("""CREATE TEMP TRIGGER reject_return BEFORE INSERT ON v2_thread_lifecycle_events
                BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        await h.store.submit(inject)
        with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
            await decision(h, "defer", identity, "retry", due_at="2099-01-01")
        assert await command(h, "show", identity) == before
        assert await h.store.read_feature(lambda conn: thread_lifecycle.pending_returns(conn, ASSISTANT)) == []
        await h.store.submit(lambda conn: conn.execute("DROP TRIGGER reject_return"))
        saved["parked"] = await decision(h, "defer", identity, "retry", due_at="2099-01-01")
    run(tmp_path, body)

    async def restart():
        store = Store(str(tmp_path / "store.db"))
        store.start()
        try:
            def shown(conn):
                return thread_registry.request(conn, ASSISTANT, "thread.show", {"thread_id": saved["id"]},
                                               OPERATOR["operator_principal"], None)

            def tick(conn, fail=False):
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    items = thread_lifecycle.due(conn, ASSISTANT, now="2099-01-02")
                    if fail:
                        raise ValueError("interrupted after consumption")
                    return items

            assert await store.read_feature(shown) == saved["parked"]
            with pytest.raises(ValueError, match="interrupted after consumption"):
                await store.submit(lambda conn: tick(conn, fail=True))
            assert await store.read_feature(shown) == saved["parked"]
            returns = await store.submit(tick)
            assert [item["return_id"] for item in returns] == [saved["parked"]["return"]["return_id"]]
            assert await store.submit(tick) == []
            assert (await store.read_feature(shown))["state"] == "open"
        finally:
            store.stop()
    asyncio.run(restart())


def test_observable_return_waits_for_event_and_unobservable_requires_date(tmp_path):
    import thread_lifecycle
    from test_assistant_owed import ASSISTANT

    async def body(h):
        await configure(h)
        await enable_evolution(h)
        waiting, other = await opened(h, "Waiting"), await opened(h, "Other")
        event = {"thread_id": other, "state": "finished"}
        with pytest.raises(ValueError, match="thread_return_required"):
            await decision(h, "defer", waiting, "unobservable", return_event={"external": "approval"})
        await decision(h, "defer", waiting, "observable", return_event=event)

        def tick(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return thread_lifecycle.due(conn, ASSISTANT, now="2099-01-01")
        assert await h.store.submit(tick) == []
        await decision(h, "finish", other, "complete", evidence="done")
        await decision(h, "reopen", other, "reopen-done")
        assert [row["thread_id"] for row in await h.store.submit(tick)] == [waiting]
        assert await h.store.submit(tick) == []
        await decision(h, "defer", waiting, "fallback", return_event={"external": "approval"}, due_at="2098-01-01")
        assert [row["thread_id"] for row in await h.store.submit(tick)] == [waiting]
    run(tmp_path, body)


def test_merge_revisions_undo_and_replay_keep_source_links(tmp_path):
    from test_thread_leads import seat, NEXT
    from test_thread_registry import tag
    import thread_registry

    async def body(h):
        await configure(h)
        await enable_evolution(h)
        source, survivor, third = [await opened(h, title) for title in ("Duplicate", "Survivor", "Third")]
        lead = await seat(h, NEXT)
        await command(h, "lead.set", source, stream=lead["stream_id"])
        await h.route("old")
        await tag(h, "old", source)
        before = await timeline(h, source)
        plan = await command(h, "merge.preview", source, survivor_id=survivor)
        assert plan["links"][0]["subject_id"] == "old" and plan["released_lead"] is not None
        await h.route("new")
        await tag(h, "new", survivor)
        args = {"request_id": "merge", "reason": "Duplicate", "survivor_id": survivor,
                "expected_revision": plan["expected_revision"],
                "expected_survivor_revision": plan["expected_survivor_revision"]}
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await command(h, "merge", source, **args)
        assert await timeline(h, source) == before
        plan = await command(h, "merge.preview", source, survivor_id=survivor)
        args.update(expected_revision=plan["expected_revision"],
                    expected_survivor_revision=plan["expected_survivor_revision"])
        merged = await command(h, "merge", source, **args)
        assert merged["state"] == "finished" and merged["lead"] is None
        assert merged["merged_into"] == survivor
        assert await command(h, "merge", source, **args) == merged
        assert await h.store.read_feature(lambda c: thread_registry.thread_source_ids(c, source)) == [survivor, source]
        assert await h.store.read_feature(lambda c: thread_registry.canonical_thread_id(c, source)) == survivor
        with pytest.raises(ValueError, match="thread_merge_invalid"):
            await command(h, "merge.preview", survivor, survivor_id=third)
        with pytest.raises(ValueError, match="thread_merge_invalid"):
            await command(h, "merge.preview", survivor, survivor_id=source)
        with pytest.raises(ValueError, match="thread_merged"):
            await command(h, "rename", source, title="Old alias")
        await h.route("later")
        await tag(h, "later", survivor)
        survivor_view = await command(h, "show", survivor)
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await decision(h, "merge.undo", source, "stale-undo", survivor_id=survivor,
                           expected_survivor_revision=plan["expected_survivor_revision"])
        undo = await decision(h, "merge.undo", source, "undo", survivor_id=survivor,
                              expected_survivor_revision=survivor_view["revision"])
        assert undo["state"] == "open" and undo["merged_into"] is None and undo["lead"] is None
        assert await h.store.read_feature(lambda c: thread_registry.thread_source_ids(c, survivor)) == [survivor]
        assert await h.store.read_feature(lambda c: thread_registry.thread_source_ids(c, source)) == [source]
        assert {row["subject_id"] for row in await timeline(h, source, kind="operator_message")} == {"old"}
        assert {row["subject_id"] for row in await timeline(h, survivor, kind="operator_message")} == {"new", "later"}
        assert await command(h, "merge", source, **args) == undo
        assert (await command(h, "show", survivor))["revision"] != plan["expected_survivor_revision"]
    run(tmp_path, body)


def test_governed_cleanup_refuses_pending_reply_but_legacy_journey_survives(tmp_path):
    from test_thread_replies import prepare, answer

    async def body(h):
        await prepare(h)
        await enable_evolution(h)
        before = await command(h, "show", h.thread)
        assert before["held"]
        with pytest.raises(ValueError, match="thread_pending_reply"):
            await decision(h, "defer", h.thread, "wait", due_at="2099-01-01")
        assert (await command(h, "show", h.thread))["revision"] == before["revision"]
        await answer(h)
        parked = await decision(h, "defer", h.thread, "wait", due_at="2099-01-01")
        assert parked["state"] == "parked" and parked["lead"] is None and parked["held"] == []
    run(tmp_path, body)


def test_private_tagged_history_blocks_merge_without_mutation(tmp_path):
    from test_thread_brief import OPERATOR
    from test_thread_filing import insert_receipt
    from test_thread_leads import OTHER, seat

    async def body(h):
        await configure(h)
        await enable_evolution(h)
        source, survivor = await opened(h, "Private"), await opened(h, "Shared")
        await seat(h, OTHER)

        def seed(conn):
            with conn:
                insert_receipt(conn, 1, request="private")
                conn.execute("UPDATE v2_send_receipts SET to_stream_id=? WHERE rowid=1", (OTHER,))
        await h.store.submit(seed)
        await h.ledger.request("tag.add", {"subject": "direct_message:private", "stream": OTHER,
                               "tag": "thread:" + source}, OPERATOR)
        before = [await timeline(h, key) for key in (source, survivor)]
        for first, second in ((source, survivor), (survivor, source)):
            with pytest.raises(ValueError, match="thread_merge_access_conflict"):
                await command(h, "merge.preview", first, survivor_id=second)
        survivor_view = await command(h, "show", survivor)
        with pytest.raises(ValueError, match="thread_merge_access_conflict"):
            await decision(h, "merge", source, "conflict", survivor_id=survivor,
                           expected_survivor_revision=survivor_view["revision"])
        assert [await timeline(h, key) for key in (source, survivor)] == before
    run(tmp_path, body)


def test_undo_restores_finished_resolution_and_due_preview_is_read_only(tmp_path):
    from test_assistant_owed import ASSISTANT
    import thread_lifecycle

    async def body(h):
        await configure(h)
        await enable_evolution(h)
        source, survivor = await opened(h, "Settled duplicate"), await opened(h, "Survivor")
        finished = await decision(h, "finish", source, "closed", evidence="receipt:duplicate")
        plan = await command(h, "merge.preview", source, survivor_id=survivor)
        await decision(h, "merge", source, "merge", survivor_id=survivor,
                       expected_survivor_revision=plan["expected_survivor_revision"])
        survivor_view = await command(h, "show", survivor)
        undone = await decision(h, "merge.undo", source, "undo", survivor_id=survivor,
                                expected_survivor_revision=survivor_view["revision"])
        assert undone["state"] == "finished" and undone["resolution"] == finished["resolution"]
        parked = await decision(h, "defer", survivor, "wait", return_event={"thread_id": source, "state": "finished"})
        await decision(h, "reopen", source, "reopen-finished")
        def read(conn):
            return thread_lifecycle.due_returns(conn, ASSISTANT, now="2099-01-01")
        once = await h.store.read_feature(read)
        assert once == await h.store.read_feature(read)
        assert [row["return_id"] for row in once] == [parked["return"]["return_id"]]
        assert (await command(h, "show", survivor))["revision"] == parked["revision"]
    run(tmp_path, body)
