"""Use real publisher-shaped Git commits through the ledger filing and read paths."""

import json
import os
import subprocess
import threading

import pytest

from store import Store
from test_thread_brief import GOAL, LANE, OPERATOR, seed_brief
from test_thread_filing import initialize_start, source_position
from test_thread_publish_tags import run
from thread_filing import ThreadLedgerFiling
from thread_ledger import ThreadLedger

ITEM = "spec_example__work"
SPEC = "work/in_progress/example__work/spec.md"
LOG = "work/in_progress/example__work/log.md"
CUTOFF = 1767225600
SOURCE = "spec_changes"


def stamp(part="status", kind="rewrite", words="Updated the status", *, path=SPEC, seat="host:seat"):
    return {"item": ITEM, "path": path, "part": part, "kind": kind, "seat": seat, "words": words}


@pytest.fixture
def memory(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    root.mkdir()
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(root))
    git(root, "init", "--quiet", "--initial-branch=main")
    return root


def git(root, *args, input=None, at=CUTOFF):
    date = f"@{at} +0000"
    return subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
         "-c", "commit.gpgsign=false", "-c", "gc.auto=0", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True,
        env={**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
    ).stdout.strip()


def write_spec(root, goal, body):
    path = root / SPEC
    path.parent.mkdir(parents=True, exist_ok=True)
    goal_line = f"epic: {goal}\n" if goal else ""
    path.write_text(f"---\nid: {ITEM}\n{goal_line}---\n{body}\n", encoding="utf-8")
    git(root, "add", SPEC)


def save(root, *stamps, request="fixture-save", at=CUTOFF):
    operation = "track" if stamps and isinstance(stamps[0], dict) and stamps[0]["path"] == LOG else "update"
    message = f"memory: {operation}\n\nMemory-Request-Id: {request}\n"
    for value in stamps:
        message += "Memory-Spec-Change: " + (value if isinstance(value, str) else json.dumps(value)) + "\n"
    git(root, "commit", "--quiet", "--allow-empty", "-F", "-", input=message, at=at)
    return git(root, "rev-parse", "HEAD")


def enable(conn):
    with conn:
        initialize_start(conn)
        conn.execute("UPDATE v2_thread_filing_state SET happened_at='2026-01-01T00:00:00.890Z' "
                     "WHERE source='started'")


def cursor(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT position,subject_id FROM v2_thread_filing_state WHERE source=? AND subject_stream=''", (SOURCE,))]


def memory_rows(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT * FROM v2_thread_entries WHERE subject_kind='spec_change' ORDER BY subject_id")]


def memory_tags(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT * FROM v2_thread_tags WHERE subject_kind='spec_change' ORDER BY id")]


async def timeline(ledger, **target):
    return (await ledger.request("timeline", {"kind": "spec_change", **target}, OPERATOR))["entries"]


def hide_object(root, revision):
    object_id = git(root, "rev-parse", revision)
    blob = root / ".git" / "objects" / object_id[:2] / object_id[2:]
    parked = root / "saved-loose-object"
    blob.rename(parked)
    return parked, blob


def test_groups_stamps_and_uses_the_committed_goal(tmp_path, memory):
    write_spec(memory, GOAL, "## Status\nFirst status")
    tracking = stamp("tracking", "append", "Added tracking line")
    status = stamp()
    log_section = stamp("log", "append", "An ordinary Log section")
    mixed = save(memory, status, log_section, tracking, request="mixed", at=CUTOFF + 1)
    ordinary_log = save(memory, log_section, request="ordinary-log", at=CUTOFF + 2)
    tracking_only = save(memory, tracking, request="tracking", at=CUTOFF + 3)
    progress_stamp = stamp("log", "append", "Actual progress", path=LOG)
    progress_file = memory / LOG
    progress_file.write_text("Actual progress\n", encoding="utf-8")
    git(memory, "add", LOG)
    progress = save(memory, progress_stamp, request="track", at=CUTOFF + 4)
    progress_file.unlink()
    rewrite = save(memory, stamp("tracking", "rewrite", "Edited tracking"), request="rewrite", at=CUTOFF + 5)
    write_spec(memory, None, "## Status\nNo goal")
    no_goal = save(memory, stamp(seat=""), request="none", at=CUTOFF + 6)

    async def body(h):
        await h.store.submit(enable)
        await h.store.submit(seed_brief)
        await ThreadLedgerFiling(h.ledger).tick()
        rows = await h.store.read_feature(memory_rows)
        assert len(rows) == 6, "each stamped save should produce one spec_change event"
        goal_entries = await timeline(h.ledger, goal=GOAL)
        assert goal_entries == await timeline(h.ledger, lane=LANE)
        by_commit = {entry["pointer"]["commit"]: entry for entry in goal_entries}
        assert set(by_commit) == {mixed, ordinary_log, tracking_only, progress, rewrite}
        assert {sha: (row["detail"], row["opening_words"]) for sha, row in by_commit.items()} == {
            mixed: ("save", tracking["words"]),
            ordinary_log: ("save", log_section["words"]),
            tracking_only: ("track", tracking["words"]),
            progress: ("track", progress_stamp["words"]),
            rewrite: ("save", "Edited tracking"),
        }
        row = by_commit[mixed]
        assert row["subject_id"] == f"{ITEM}@{mixed}"
        assert row["subject_stream"] == ""
        assert row["author"] == "host:seat"
        assert row["happened_at"] == "2026-01-01T00:00:01.000000Z"
        assert row["pointer"] == {"commit": mixed, "path": SPEC, "request_id": "mixed",
                                  "stamps": [status, log_section, tracking]}
        episodes = (await h.ledger.request("tags", {"subject": f"spec_change:{ITEM}@{no_goal}"}, OPERATOR))["episodes"]
        assert [(tag["target_kind"], tag["target_id"], tag["origin"], tag["set_by"]) for tag in episodes] == [
            ("none", "", "event", "daemon"),
        ]
        assert next(row[5] for row in rows if row[2] == f"{ITEM}@{no_goal}") == "unknown"
        assert (await h.ledger.request("audit", {}, OPERATOR))["categories"]["none"]["by_kind"] == {"spec_change": 1}
    run(tmp_path, body)


def test_cutoff_and_bounded_audit_positions(tmp_path, memory, monkeypatch):
    import thread_tags

    write_spec(memory, GOAL, "## Status\nInitial status")
    save(memory, stamp(), at=CUTOFF - 1)
    same_second = save(memory, stamp(), at=CUTOFF)
    save(memory, "error")
    for index in range(197):
        frontier = save(memory, request=f"unstamped-{index}")
    last = save(memory, stamp())
    assert git(memory, "rev-list", "--count", "HEAD") == "201"

    async def body(h):
        await h.store.submit(enable)
        filing = ThreadLedgerFiling(h.ledger)
        before = await h.ledger.request("audit", {}, OPERATOR)
        assert before.get("commits_not_yet_read") == 201
        assert (await filing.tick()).get(SOURCE) == 200
        assert await h.store.read_feature(cursor) == [(200, frontier)]
        halfway = await h.ledger.request("audit", {}, OPERATOR)
        assert halfway["commits_not_yet_read"] == 1
        assert halfway["reached"][SOURCE] == "2026-01-01T00:00:00.000000Z"
        assert "commits not yet read 1" in halfway["text"]
        assert [row["pointer"]["commit"] for row in await timeline(h.ledger, goal=GOAL)] == [same_second]
        assert (await filing.tick())[SOURCE] == 1
        assert await h.store.read_feature(cursor) == [(201, last)]
        probes, _, _ = h.store.feature_read_diag.ops.get("ThreadLedgerFiling._spec_change_decision", (0, 0, 0))
        assert probes == 2, "memory filing probes should count under the thread ledger feature"
        assert (await h.ledger.request("audit", {}, OPERATOR))["commits_not_yet_read"] == 0
        assert {row["pointer"]["commit"] for row in await timeline(h.ledger, goal=GOAL)} == {same_second, last}

        async def unexpected_write(fn):
            pytest.fail("idle or disabled filing submitted a writer job")

        def pause(conn):
            with conn:
                thread_tags.set_setting(conn, thread_tags.FILING, "off")

        with monkeypatch.context() as patch:
            patch.setattr(h.ledger, "write", unexpected_write)
            assert (await filing.tick())[SOURCE] == 0
            await h.store.submit(pause)
            save(memory, stamp(), request="paused")
            assert await filing.tick() == {}
        assert await h.store.read_feature(cursor) == [(201, last)]
    run(tmp_path, body)


def test_same_length_divergence_preserves_cursor_and_other_sources(tmp_path, memory):
    write_spec(memory, GOAL, "## Status\nAccepted")
    original = save(memory, stamp())

    async def body(h):
        await h.store.submit(enable)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        assert await h.store.read_feature(cursor) == [(1, original)]
        git(memory, "commit", "--quiet", "--amend", "--no-edit", at=CUTOFF + 1)
        divergent = git(memory, "rev-parse", "HEAD")
        assert divergent != original
        try:
            route = await h.route("during-memory-divergence")
            report = await filing.tick()
            audit = await h.ledger.request("audit", {}, OPERATOR)
            assert audit["commits_not_yet_read"] is None
            assert "commits not yet read unavailable" in audit["text"]
            assert report["routes"] == 1
            assert await h.store.read_feature(lambda conn: source_position(conn, "routes")) == route["event_id"]
            assert await h.store.read_feature(cursor) == [(1, original)]
            assert [row["pointer"]["commit"] for row in await timeline(h.ledger, goal=GOAL)] == [original]
        finally:
            git(memory, "update-ref", "refs/heads/main", original, divergent)
        recovered = save(memory, stamp(), request="recovery")
        await filing.tick()
        assert await h.store.read_feature(cursor) == [(2, recovered)]
        assert (await h.ledger.request("audit", {}, OPERATOR))["commits_not_yet_read"] == 0
    run(tmp_path, body)


def test_partial_git_read_never_inserts_an_incomplete_page(tmp_path, memory, monkeypatch):
    write_spec(memory, GOAL, "## Status\nAccepted seed")
    original = save(memory)

    async def body(h):
        await h.store.submit(enable)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        assert await h.store.read_feature(cursor) == [(1, original)]
        write_spec(memory, GOAL, "## Status\nFirst readable save")
        first = save(memory, stamp(), request="readable")
        write_spec(memory, GOAL, "## Status\nSecond unreadable save")
        second = save(memory, stamp(), request="unreadable")

        import thread_tags
        git_reader = thread_tags.subprocess.run
        reads = []

        def observe(args, *extra, **options):
            if args[0] == "git":
                assert threading.current_thread() is not h.store._thread
                reads.append(args)
            return git_reader(args, *extra, **options)

        parked, blob = hide_object(memory, f"{second}:{SPEC}")
        try:
            await h.route("during-memory-read-failure")
            with monkeypatch.context() as patch:
                patch.setattr(thread_tags.subprocess, "run", observe)
                report = await filing.tick()
            assert any(f"{first}:{SPEC}" in call for call in reads)
            assert any(f"{second}:{SPEC}" in call for call in reads)
            assert report["routes"] == 1
            assert await h.store.read_feature(cursor) == [(1, original)]
            assert await h.store.read_feature(memory_rows) == []
            assert await h.store.read_feature(memory_tags) == []
        finally:
            parked.rename(blob)
        await filing.tick()
        assert await h.store.read_feature(cursor) == [(3, second)]
        assert {row["pointer"]["commit"] for row in await timeline(h.ledger, goal=GOAL)} == {first, second}
    run(tmp_path, body)


def test_restart_rebuild_and_memory_only_reset_preserve_corrections(tmp_path, memory):
    write_spec(memory, GOAL, "## Status\nFirst save")
    first = save(memory, stamp(), request="before-restart")
    first_subject = f"{ITEM}@{first}"

    async def body(h):
        await h.store.submit(enable)
        await h.route("unrelated-route")
        await ThreadLedgerFiling(h.ledger).tick()
        assert await h.store.read_feature(cursor) == [(1, first)]
        assert h.store.stop()
        write_spec(memory, GOAL, "## Status\nWritten while stopped")
        second = save(memory, stamp(words="Written while stopped"), request="while-stopped")
        second_subject = f"{ITEM}@{second}"
        reopened = Store(str(tmp_path / "store.db"))
        reopened.start()
        try:
            ledger = ThreadLedger(reopened)
            await ledger.initialize()
            filing = ThreadLedgerFiling(ledger)
            assert (await filing.tick())[SOURCE] == 1
            assert (await filing.tick())[SOURCE] == 0
            assert {row["subject_id"] for row in await timeline(ledger, goal=GOAL)} == {first_subject, second_subject}
            await ledger.request("tag.add", {"subject": f"spec_change:{first_subject}", "tag": "goal:epic_other"},
                                 OPERATOR)
            before_tags = await reopened.read_feature(memory_tags)

            def erase_entries(conn):
                with conn:
                    conn.execute("DELETE FROM v2_thread_entries WHERE subject_kind='spec_change'")

            await reopened.submit(erase_entries)
            assert (await ledger.request("rebuild", {}, OPERATOR))["counts"]["spec_change"] == 2
            before_entries = await reopened.read_feature(memory_rows)
            assert await reopened.read_feature(memory_tags) == before_tags
            assert await reopened.read_feature(cursor) == [(2, second)]

            for revision in (f"{second}:{SPEC}", second):
                parked, blob = hide_object(memory, revision)
                try:
                    with pytest.raises(ValueError, match="thread_rebuild_source_unavailable"):
                        await ledger.request("rebuild", {}, OPERATOR)
                    assert await reopened.read_feature(memory_rows) == before_entries
                finally:
                    parked.rename(blob)

            def other_cursors(conn):
                return [tuple(row) for row in conn.execute(
                    "SELECT * FROM v2_thread_filing_state WHERE source<>? ORDER BY source,subject_stream,subject_id",
                    (SOURCE,),
                )]

            saved_other = await reopened.read_feature(other_cursors)

            def delete_subject_and_reset(conn):
                with conn:
                    conn.execute("DELETE FROM v2_thread_entries WHERE subject_kind='spec_change' AND subject_id=?",
                                 (second_subject,))
                    conn.execute("DELETE FROM v2_thread_tags WHERE subject_kind='spec_change' AND subject_id=?",
                                 (second_subject,))
                    conn.execute("DELETE FROM v2_thread_filing_state WHERE source=? AND subject_stream=''", (SOURCE,))

            await reopened.submit(delete_subject_and_reset)
            assert (await filing.tick())[SOURCE] == 2
            assert (await filing.tick())[SOURCE] == 0
            rebuilt = await reopened.read_feature(memory_rows)
            assert [row[:-1] for row in rebuilt] == [row[:-1] for row in before_entries]
            new_tags = await reopened.read_feature(memory_tags)
            assert [row for row in new_tags if row[3] == first_subject] == [
                row for row in before_tags if row[3] == first_subject
            ]
            assert sum(row[3] == second_subject for row in new_tags) == 1
            assert await reopened.read_feature(other_cursors) == saved_other
        finally:
            reopened.stop()
            h.store.start()
    run(tmp_path, body)


@pytest.mark.asyncio
async def test_verified_desk_corrects_filed_spec_change_under_actor_lock(tmp_path, memory, monkeypatch):
    from hashlib import sha256

    from main import assemble_server
    from notification_answer_fixture import fixture
    from store import STREAM_TOKEN_HASH_VERSION
    from test_thread_wiring import SEAT, TOKEN, _fixture_composite, _socket
    import thread_tags

    write_spec(memory, GOAL, "## Status\nFiled save")
    sha = save(memory, stamp())
    git(memory, "switch", "--quiet", "-c", "draft")
    draft = save(memory, stamp(words="Draft save"), request="draft-save")
    git(memory, "switch", "--quiet", "main")
    async with fixture(tmp_path, host="fixture-host") as (_, _, comms, _, sessions, store):
        await store.update_session("fixture-host", "v2-test", pane_pid="4242")
        await sessions.refresh()
        generation = sessions.get(SEAT)["session_generation"]
        await store.grant_stream_token("fixture-host", "v2-test", sha256(TOKEN.encode()).hexdigest(),
                                       STREAM_TOKEN_HASH_VERSION)
        server = assemble_server(host="127.0.0.1", port=0, store=store, sessions=sessions, comms=comms,
                                 local_host="fixture-host")
        await server.thread_ledger.initialize()
        composite = await _fixture_composite(server, store, generation)
        await sessions.refresh()
        await store.submit(enable)
        await ThreadLedgerFiling(server.thread_ledger).tick()
        assert len(await store.read_feature(memory_rows)) == 1
        lock = server.host_transfer.actor_lock((SEAT, generation))
        native_read = store.read_feature
        native_apply = thread_tags.apply_tag

        async def unlocked_read(fn, **options):
            assert not lock.locked(), "tag correction awaited a feature read under the desk actor lock"
            return await native_read(fn, **options)

        def guarded_write(*args, **kwargs):
            assert lock.locked(), "tag correction lost the desk actor lock at the writer"
            return native_apply(*args, **kwargs)

        def unexpected_git(*args, **kwargs):
            raise AssertionError("tag correction read Git")

        port = await server.bind()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(store, "read_feature", unlocked_read)
                patch.setattr(thread_tags, "apply_tag", guarded_write)
                patch.setattr(thread_tags, "memory_git", unexpected_git)
                async with _socket(f"ws://127.0.0.1:{port}", seat=SEAT) as rpc:
                    result = await rpc("thread_ledger.tag.add", "change-goal", subject=f"spec_change:{ITEM}@{sha}",
                                       tag="goal:epic_other")
                    assert result["type"] == "thread_ledger.tag.add.ok", result
                    assert result["episode"]["target_id"] == "epic_other"
                    assert result["episode"]["origin"] == "correction"
                    refused = await rpc("thread_ledger.tag.add", "draft-correction",
                                        subject=f"spec_change:{ITEM}@{draft}", tag="goal:epic_other")
                    assert refused.get("error_code") == "thread_subject_not_found", refused
                assert len(await store.read_feature(memory_rows)) == 1
        finally:
            await composite.stop()
            await server.close()



def test_rebuild_resolves_a_full_healthy_spec_page_off_store_readers(tmp_path, memory, monkeypatch):
    import thread_tags

    write_spec(memory, GOAL, "## Status\nHealthy history")
    for number in range(200):
        save(memory, stamp(), request=f"filed-{number}")

    async def body(h):
        await h.store.submit(enable)
        assert (await ThreadLedgerFiling(h.ledger).tick())[SOURCE] == 200
        before = await h.store.read_feature(memory_rows)
        assert len(before) == 200

        native = thread_tags.memory_git
        commit_reads = 0

        def off_store_workers(*args, **kwargs):
            nonlocal commit_reads
            workers = (h.store._thread, h.store._history.thread, h.store._feature.thread)
            assert threading.current_thread() not in workers, "rebuild ran Git inside a Store callback"
            if args[1] == "log":
                commit_reads += 1
            return native(*args, **kwargs)

        monkeypatch.setattr(thread_tags, "memory_git", off_store_workers)
        assert (await h.ledger.request("rebuild", {}, OPERATOR))["counts"]["spec_change"] == 200
        assert commit_reads == 1
        rebuilt = await h.store.read_feature(memory_rows)
        assert [row[:-1] for row in rebuilt] == [row[:-1] for row in before]

    run(tmp_path, body)
