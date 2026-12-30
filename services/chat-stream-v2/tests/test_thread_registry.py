"""Named threads share the existing tag, authority and timeline paths."""
import sqlite3
from types import SimpleNamespace

import pytest

import thread_tags as tags
from test_assistant_owed import ASSISTANT, ROOT, auth, note, reply
from test_thread_brief import GOAL, LANE, OPERATOR, Questions, seed_brief
from test_thread_filing import insert_receipt
from test_thread_publish_tags import require_tags, run
from test_thread_tags import ADVISOR, OTHER

BASE = "goal,lane,management,idea,issue,general_question"
ENABLED = BASE + ",thread"
UNKNOWN = "thr-" + "0" * 32


async def configure(h, kinds=ENABLED):
    await h.ledger.request("setting.set", {"name": tags.KINDS, "value": kinds}, OPERATOR)


async def command(h, action, identity=None, *, caller=OPERATOR, **args):
    if identity:
        args["thread_id"] = identity
    return await h.ledger.request("thread." + action, args, caller)


async def desk_reopen(h, identity, key, **options):
    """Resume a finished test discussion through its bound assistant with the exact approved ruling."""
    from contextlib import closing
    from _shared.notifications_store import NotificationStore
    from test_thread_filing import set_stored_answer

    binding = await h.ledger.composite.binding()
    desk = dict(token_verified=True, stream_id=binding["stream_id"], session_generation=binding["generation"])
    if not h.ledger.questions_path:
        h.ledger.questions_path = str(h.ledger.store.path) + ".questions"
    ruling = "resume-" + key
    with closing(NotificationStore(h.ledger.questions_path)) as db:
        args = dict(thread_id=identity, ruling_id=ruling, reason="Resume discussion",
                    expected_revision=(await command(h, "show", identity))["revision"])
        args.update(options)
        proposal = await h.ledger.request("thread.proposal", dict(args, action="thread.reopen"), desk)
        db.create_agent_question(envelope={**proposal["question"], "producer_stream_id": desk["stream_id"],
                                           "producer_session_generation": desk["session_generation"]})
        set_stored_answer(db, ruling, {"actor_class": "direct_operator", "actor_verified": True, "selections": ["approve"]})
        return await h.ledger.request("thread.reopen", args, desk)


async def opened(h, title):
    return (await command(h, "open", title=title))["thread_id"]


async def timeline(h, identity, **args):
    page = await h.ledger.request("timeline", {"thread": identity, **args}, OPERATOR)
    return page["entries"]


async def tag(h, message, identity, action="add", **reason):
    return await h.ledger.request("tag." + action, {
        "subject": "operator_message:" + message, "tag": "thread:" + identity, **reason,
    }, OPERATOR)


def test_thread_identity_and_exclusivity():
    kinds = ENABLED.split(",")
    target = tags.parse_tag("thread:" + UNKNOWN, kinds)
    assert target == ("thread", UNKNOWN)
    for invalid in ("thread", "thread:generic", "thread:" + UNKNOWN + "1", "thread:" + UNKNOWN.upper()):
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            tags.parse_tag(invalid, kinds)
    for exclusive in (tags.NONE, tags.GENERAL_QUESTION):
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            tags.assert_tag_set([target, exclusive])


def test_separate_shared_and_retired_membership(tmp_path):
    async def body(h):
        await configure(h)
        first, second = await opened(h, "First"), await opened(h, "Second")
        assert first != second
        for key, identity in (("red", first), ("blue", second)):
            await h.route(key)
            await tag(h, key, identity)
        for key, identity in (("red", first), ("blue", second)):
            entries = await timeline(h, identity)
            assert len(entries) == 2
            event, = [row for row in entries if row["entry_kind"] == "thread_event"]
            assert event["pointer"]["thread_id"] == identity and event["detail"] == "opened"
            assert [row["subject_id"] for row in entries if row["entry_kind"] == "operator_message"] == [key]

        await tag(h, "red", second)
        for identity in (first, second):
            shared, = [row for row in await timeline(h, identity) if row["subject_id"] == "red"]
            assert shared["subject_stream"] == ASSISTANT
        await tag(h, "red", first, "remove")
        assert not await timeline(h, first, kind="operator_message")
        assert {r["subject_id"] for r in await timeline(h, second, kind="operator_message")} == {"red", "blue"}
    run(tmp_path, body)


def test_events_cannot_be_retagged(tmp_path):
    async def body(h):
        await configure(h)
        first, second = await opened(h, "First"), await opened(h, "Second")
        before = [await timeline(h, identity) for identity in (first, second)]
        subject = {"subject": "thread_event:" + before[0][0]["subject_id"]}
        for action, args in (("tag.add", {"tag": "thread:" + second}),
                             ("tag.remove", {"tag": "thread:" + first}), ("tags", {})):
            with pytest.raises(ValueError, match="thread_subject_invalid"):
                await h.ledger.request(action, subject | args, OPERATOR)
        assert [await timeline(h, identity) for identity in (first, second)] == before
    run(tmp_path, body)


def test_state_and_title_follow_sequence_even_at_same_time(tmp_path, monkeypatch):
    async def body(h):
        await configure(h)
        await h.route("idea")
        stamp = tags.timestamp()
        original = tags.timestamp
        monkeypatch.setattr(tags, "timestamp", lambda value=None: original(value) if value else stamp)
        identity = await opened(h, "Original")
        await tag(h, "idea", identity)
        subject = {"subject": "operator_message:idea"}
        episodes = await h.ledger.request("tags", subject, OPERATOR)
        title, finished = "Original", False
        for action, state, new_title in [
            ("rename", "open", "New"), ("park", "parked", None), ("rename", "parked", "Later"),
            ("reopen", "open", None), ("finish", "finished", None), ("rename", "finished", "Final"),
            ("reopen", "open", None), ("park", "parked", None), ("finish", "finished", None),
        ]:
            before = await timeline(h, identity)
            args = {"title": new_title} if new_title else {}
            title = new_title or title
            event = {"rename": "renamed", "park": "parked", "reopen": "reopened", "finish": "finished"}[action]
            if finished and action in ("reopen", "park"):
                args = dict(request_id=f"{action}-{len(before)}", reason="Later", due_at="2099-01-01T00:00:00Z",
                            expected_revision=(await command(h, "show", identity))["revision"])
            finished = finished or action == "finish"
            async def apply():
                if action == "reopen" and finished:
                    return await desk_reopen(h, identity, args["request_id"], **args)
                return await command(h, action, identity, **args)
            result = await apply()
            # What a finish left behind is no part of the thread itself.
            result = {key: value for key, value in result.items() if key not in ("agent", "duties", "open_owed_ids")}
            assert (result["thread_id"], result["title"], result["state"]) == (identity, title, state)
            after = await timeline(h, identity)
            assert len(after) == len(before) + 1 and all(r in after for r in before)
            added, = [r for r in after if r not in before]
            assert (added["detail"], added["happened_at"]) == (event, stamp)
            assert await command(h, "show", identity) == result
            listed, = (await command(h, "list", state=state))["threads"]
            assert (listed["thread_id"], listed["title"], listed["state"]) == (identity, title, state)
            other = "parked" if state == "open" else "open"
            assert (await command(h, "list", state=other))["threads"] == []
            again = await apply()
            assert {key: value for key, value in again.items() if key not in ("agent", "duties", "open_owed_ids")} == result
            assert await timeline(h, identity) == after
            assert (await h.ledger.request("tags", subject, OPERATOR))["episodes"] == episodes["episodes"]
            if state == "finished":
                with pytest.raises(ValueError, match="^(thread_transition_invalid|thread_revision_conflict)$"):
                    await command(h, "park", identity)
                assert await timeline(h, identity) == after
    run(tmp_path, body)


def test_open_retry_and_atomic_failure(tmp_path):
    async def body(h):
        await configure(h)
        args = {"title": "Retry", "request_id": "stable"}
        def fail_after_registry(conn):
            conn.execute("""CREATE TEMP TRIGGER reject_event BEFORE INSERT ON v2_thread_events
                WHEN EXISTS (SELECT 1 FROM v2_threads WHERE thread_id=NEW.thread_id)
                BEGIN SELECT RAISE(ABORT, 'injected'); END""")
        await h.store.submit(fail_after_registry)
        with pytest.raises(sqlite3.IntegrityError, match="injected"):
            await command(h, "open", **args)

        def counts(conn):
            conn.execute("DROP TRIGGER reject_event")
            return [conn.execute("SELECT count(*) FROM " + t).fetchone()[0]
                    for t in ("v2_threads", "v2_thread_events", "v2_thread_entries")]
        assert await h.store.submit(counts) == [0, 0, 0]
        first = await command(h, "open", **args)
        assert first["stream_id"] == ASSISTANT
        assert await command(h, "open", **args) == first
        assert len((await command(h, "list"))["threads"]) == 1
        event, = await timeline(h, first["thread_id"])
        assert event["detail"] == "opened"
        for bad in ("", "   ", "two\nlines", "one\u2028two", "\x1b", 23):
            for action, key in (("open", None), ("rename", first["thread_id"])):
                with pytest.raises(ValueError, match="thread_title_invalid"):
                    await command(h, action, key, title=bad)
        assert await timeline(h, first["thread_id"]) == [event]
        changed = await command(h, "rename", first["thread_id"], title="Revised")
        assert await command(h, "open", **args) == changed
        assert len(await timeline(h, first["thread_id"])) == 2
    run(tmp_path, body)


def test_paging_and_rebuild_from_event_rows(tmp_path, monkeypatch):
    async def body(h):
        await configure(h)
        async def audit():
            return (await h.ledger.request("audit", {}, OPERATOR))["categories"]
        initial = await audit()
        stamp = tags.timestamp()
        original = tags.timestamp
        monkeypatch.setattr(tags, "timestamp", lambda value=None: original(value) if value else stamp)
        monkeypatch.setattr("thread_ledger.REBUILD_PAGE_SIZE", 2)
        identity = await opened(h, "First")
        for key in ("red", "blue", "green"):
            await h.route(key)
            await tag(h, key, identity)
        await command(h, "finish", identity)
        finished = await command(h, "rename", identity, title="Last")
        assert finished["state"] == "finished"
        assert (await audit())["never_tagged"] == initial["never_tagged"]
        expected = await timeline(h, identity)
        assert len(expected) == 6
        assert [r["happened_at"] for r in expected] == sorted((r["happened_at"] for r in expected), reverse=True)
        events = [r for r in expected if r["entry_kind"] == "thread_event"]
        assert {r["detail"] for r in events} == {"opened", "finished", "renamed"}

        async def check_pages():
            assert await command(h, "show", identity) == finished
            listed, = (await command(h, "list"))["threads"]
            assert listed["title"] == "Last" and listed["state"] == "finished"
            assert await timeline(h, identity, kind="thread_event") == events
            assert await timeline(h, identity, before=stamp) == [r for r in expected if r["happened_at"] < stamp]
            rows, cursor = [], None
            for _ in range(4):
                page = await h.ledger.request("timeline", {"thread": identity, "limit": 2,
                                                           "after_key": cursor}, OPERATOR)
                assert len(page["entries"]) <= 2
                rows.extend(page["entries"])
                cursor = page["next_key"]
            assert cursor is None and rows == expected
            assert (await audit())["missing_source"] == initial["missing_source"]

        await check_pages()
        def delete_entries(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_entries WHERE entry_kind='thread_event'")
        await h.store.submit(delete_entries)
        assert not await timeline(h, identity, kind="thread_event")
        result = await h.ledger.request("rebuild", {}, OPERATOR)
        assert result["counts"]["thread_event"] == 3 and not result["missing"]
        await check_pages()
    run(tmp_path, body)


def test_future_event_survives_rollback_and_rebuild(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "First")
        await command(h, "park", identity)
        before = await command(h, "rename", identity, title="Later")

        def newer_writer(conn):
            with conn:
                sequence = conn.execute("""INSERT INTO v2_thread_events
                    (thread_id,operation,actor,actor_generation,created_at)
                    VALUES (?, 'future_event', ?, ?, ?)""", (identity, ROOT, h.generation, tags.timestamp())).lastrowid
                entry = tags.resolve(conn, "thread_event", str(sequence), "")
                assert entry.detail == "future_event" and entry.pointer["thread_id"] == identity
                tags.ensure_entry(conn, entry)
                return str(sequence)

        key = await h.store.submit(newer_writer)

        async def check():
            shown = await command(h, "show", identity)
            assert shown["revision"] != before["revision"]
            assert {k: v for k, v in shown.items() if k != "revision"} == {
                k: v for k, v in before.items() if k != "revision"}
            listed, = (await command(h, "list", state="parked"))["threads"]
            assert (listed["thread_id"], listed["title"], listed["state"]) == (identity, "Later", "parked")
            events = await timeline(h, identity, kind="thread_event")
            assert events == await timeline(h, identity) and len(events) == 4
            extra, = [row for row in events if row["subject_id"] == key]
            assert extra["detail"] == "future_event" and not extra["source_missing"]
            assert extra["pointer"]["thread_id"] == identity

        await check()

        def remove_entry(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_entries WHERE subject_kind='thread_event' AND subject_id=?", (key,))

        await h.store.submit(remove_entry)
        assert len(await timeline(h, identity)) == 3
        await h.ledger.request("rebuild", {}, OPERATOR)
        await check()
    run(tmp_path, body)


def test_unknown_publication_target_is_reported_and_stored(tmp_path):
    async def body(h):
        await configure(h)
        await h.store.submit(seed_brief)
        async def unknown():
            return (await h.ledger.request("audit", {}, OPERATOR))["categories"]["unknown_target"]
        before = await unknown()
        await h.route("reference")
        value = "thread:" + UNKNOWN
        published = await h.composite.publish(note(h, "proposal", ref="message:reference", tags=["idea", value]),
                                              actor_stream_id=ROOT)
        assert published["tags_unresolved"] == [value]
        rows = (await h.ledger.request("tags", {"subject": "publication:" + published["publication_key"]},
                                       OPERATOR))["episodes"]
        assert [(r["target_kind"], r["target_id"]) for r in rows] == [("idea", ""), ("thread", UNKNOWN)]
        after = await unknown()
        assert after["total"] == before["total"] + 1
        assert after["examples"][0]["target_id"] == UNKNOWN
        registered = await opened(h, "Follow-up")
        known = note(h, "follow-up", ref="message:reference", tags=["thread:" + registered, "issue"])
        result = await h.composite.publish(known, actor_stream_id=ROOT)
        assert result["tags_unresolved"] == [] and await unknown() == after
        entry, = await timeline(h, registered, kind="publication")
        assert entry["subject_id"] == result["publication_key"]
    run(tmp_path, body)


def test_role_matrix_for_thread_commands(tmp_path, monkeypatch):
    async def body(h):
        await configure(h)
        ledger = h.ledger
        async def seat(stream, pid):
            row = await h.store.open_session(*stream.split(":"), provider="codex", pane_pid=pid)
            return {"token_verified": True, "stream_id": stream, "session_generation": row["session_generation"]}
        advisor, other = await seat(ADVISOR, "4243"), await seat(OTHER, "4244")
        ledger.server = SimpleNamespace(lane_rulings=SimpleNamespace(binding_conn=lambda _: {
            "state": "ready", "stream_id": ADVISOR, "generation": advisor["session_generation"]}))
        authorize = ledger._authorize

        def check_transaction(conn, action, caller):
            if action in {"thread.open", "thread.rename", "thread.park", "thread.reopen", "thread.finish"}:
                assert conn.in_transaction
            return authorize(conn, action, caller)

        monkeypatch.setattr(ledger, "_authorize", check_transaction)
        for caller in (OPERATOR, auth(h)):
            identity = (await command(h, "open", caller=caller, title="Idea"))["thread_id"]
            key = {"thread_id": identity}
            writes = [("thread.open", {"title": "New"}), ("thread.rename", key | {"title": "Updated"}),
                      ("thread.park", key), ("thread.reopen", key), ("thread.finish", key)]
            reads = [("thread.show", key), ("thread.list", {}), ("timeline", {"thread": identity})]
            for action, args in writes[1:] + reads:
                assert (await ledger.request(action, args, caller))["text"]
            entries = await timeline(h, identity)
            assert len(entries) == 5
            for row in entries:
                assert row["author"] == caller.get("stream_id", caller.get("operator_principal"))
                assert row["pointer"]["actor_generation"] == caller.get("session_generation")
        def seed(conn):
            with conn:
                insert_receipt(conn, 1, request="mine")
                conn.execute("UPDATE v2_send_receipts SET to_stream_id=?", (OTHER,))
        await h.store.submit(seed)
        own = {"subject": "direct_message:mine", "tag": "thread:" + identity}
        await ledger.request("tag.add", own, other)
        for action, args in reads:
            assert (await ledger.request(action, args, advisor))["text"]
        for caller in (advisor, other, OPERATOR | {"scoped_principal": True}, OPERATOR | {"dot_principal": True},
                       auth(h) | {"session_generation": "stale"}):
            for action, args in writes + ([] if caller == advisor else reads):
                with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                    await ledger.request(action, args, caller)
        assert any(r["subject_id"] == "mine" for r in await timeline(h, identity))
    run(tmp_path, body)


def test_work_placement_briefs_and_required_reasons_with_a_thread_tag(tmp_path):
    from thread_delivery_events import _placement

    async def body(h):
        await h.store.submit(seed_brief)
        h.ledger.server = SimpleNamespace(notify=SimpleNamespace(_db=Questions()))
        await require_tags(h)
        route = await h.route("proposal")
        await h.route("last")
        message = {"subject": "operator_message:proposal"}
        decision = SimpleNamespace(witness={}, sources=[("operator_message", ASSISTANT, "proposal")])
        work = {"goal": GOAL, "lane": LANE}

        async def snapshot():
            placement = await h.store.submit(lambda conn: _placement(conn, decision))
            assert placement[0] == sorted(work.items())
            views = []
            for kind, key in work.items():
                target = {kind: key}
                rows = (await h.ledger.request("timeline", target, OPERATOR))["entries"]
                assert [row["subject_id"] for row in rows] == ["proposal"]
                brief = (await h.ledger.request("brief", target, OPERATOR))["text"]
                assert "operator_message:proposal" in brief
                views.append((rows, brief))
            return placement, views

        for kind, key in work.items():
            await h.ledger.request("tag.add", message | {"tag": f"{kind}:{key}"}, OPERATOR)
        expected = await snapshot()
        await tag(h, "proposal", await opened(h, "Proposal"))
        assert await snapshot() == expected
        with pytest.raises(ValueError, match="^assistant_publish_tags_required"):
            await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        last = {"subject": "operator_message:last", "tag": "lane:" + LANE}
        await h.ledger.request("tag.add", last, OPERATOR)
        with pytest.raises(ValueError, match="thread_tag_none_reason_required"):
            await h.ledger.request("tag.remove", last, OPERATOR)
        result = await h.ledger.request("tag.remove", last | {"none_reason": "No place"}, OPERATOR)
        assert result["episode"]["none_reason"] == "No place"
    run(tmp_path, body)


def test_desk_classifies_two_threads_through_cli(tmp_path):
    from test_assistant_batched_replies import classify_args, daemon, land

    with daemon(tmp_path) as (state, cli):
        def ledger(*args):
            return cli("thread-ledger", *args, "--json")
        first = ledger("thread", "open", "--title", "First", "--request-id", "retry")["thread_id"]
        assert ledger("thread", "open", "--title", "First", "--request-id", "retry")["thread_id"] == first
        second = ledger("thread", "open", "--title", "Second")["thread_id"]
        targets = ["idea", "management", "issue", "goal:" + GOAL, "lane:" + LANE,
                   "thread:" + first, "thread:" + second]
        dispatch = land(state, tmp_path, "both")
        assert cli(*classify_args(dispatch, "classification", {"both": {"tags": targets}}))["status"] == "committed"
        live = ledger("tags", "--subject", "operator_message:both")["episodes"]
        assert {tags.tag_text((r["target_kind"], r["target_id"])) for r in live} == set(targets)
        for identity in (first, second):
            rows = ledger("timeline", "--thread", identity)["entries"]
            assert len(rows) == 2
            assert {r["subject_id"] for r in rows if r["entry_kind"] == "operator_message"} == {"both"}
        ledger("thread", "park", first)
        ledger("thread", "reopen", first)
        ledger("thread", "finish", first)
        ledger("thread", "rename", first, "--title", "Complete")
        assert ledger("thread", "show", first)["title"] == "Complete"
        row, = ledger("thread", "list", "--state", "finished")["threads"]
        assert row["thread_id"] == first and row["title"] == "Complete"
        assert len(ledger("timeline", "--thread", first, "--kind", "thread_event")["entries"]) == 5
