"""Points are derived from saved facts. Filing statements are kept beside them."""

import json

import pytest

from test_thread_lead_moves import auth, seat
from test_thread_post_wire import daemon
from test_thread_registry import OPERATOR, command
from test_thread_status import input_source, public_thread, read, status_cli, update
from test_thread_status_enforcement import enable

SPEC = "spec_fixture__points"
OTHER = "spec_fixture__other"
GOAL = "epic_fixture_points"


async def index(h):
    """Observed specs and goals, as the work index stores them."""
    def write(conn):
        with conn:
            for spec, quality in ((SPEC, "fresh"), (OTHER, "fresh"), ("spec_fixture__gone", "missing")):
                record = {"member": {"spec_id": spec, "observation": {"quality": quality}}}
                conn.execute("INSERT OR REPLACE INTO v2_work_item_observations VALUES (?,?)", (spec, json.dumps(record)))
            conn.execute("INSERT OR REPLACE INTO v2_work_index_state VALUES (1,?)",
                         (json.dumps({"available": True, "goal_observations": {GOAL: {"quality": "fresh"}}}),))
    await h.store.submit(write)


async def ready(h):
    desk = await public_thread(h)
    await enable(h)
    await index(h)
    goal = await input_source(h, "goal", "Build it")
    await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": goal}])
    return desk


def spec(identity=SPEC):
    return {"kind": "spec", "id": identity}


def numbers(saved):
    return [item["point"] for item in saved["points"]]


async def untag(h, key):
    """Take the message out of the thread. Its last tag needs a reason."""
    await h.ledger.request("tag.remove", {"subject": "operator_message:" + key, "tag": "thread:" + h.thread,
                                          "none_reason": "No work lane applies"}, OPERATOR)


async def lookup(h, *, caller=None, **selector):
    result = await h.ledger.request("thread.points", selector, caller or auth(h.source))
    assert result["next"] is None
    return result["points"]


async def points_cli(h, *selector):
    import asyncio
    import os
    import sys

    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"], "HOME": os.environ["HOME"],
           "AGENT_ORCH_STREAM_ID": h.source[0], "AGENT_ORCH_STREAM_TOKEN": h.token, "AGENT_ORCH_WS_URL": h.url,
           "AGENT_ORCH_HOST_ID": "node-a"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", "thread-ledger", "thread", "points", "--json", *selector,
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), 15)
    assert proc.returncode == 0, (out, err)
    return json.loads(out)["points"]


@pytest.mark.asyncio
async def test_one_call_saves_five_points_from_one_message_and_reads_them_both_ways(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        await index(h)
        goal = await input_source(h, "goal", "Build it")
        voice = await input_source(h, "voice", "Five things")
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": goal}])
        changes = [
            {"kind": "decision", "choice": "Count every message", "source": voice, "home": spec()},
            {"kind": "decision", "choice": "No loose ends", "source": voice, "home": spec()},
            {"kind": "check", "check_id": "links", "text": "Links both ways", "state": "open", "source": voice, "home": spec(OTHER)},
            {"kind": "idea", "text": "Show them on cards", "source": voice, "home": {"kind": "goal", "id": GOAL}},
            {"kind": "idea", "text": "Tell the desk", "source": voice, "home": {"kind": "rule", "id": "Closing threads"}},
        ]
        saved = await status_cli(h, "update", "--key", "voice", changes=changes)
        assert saved["changed"] == 5
        assert [(item["change"], item["id"]) for item in saved["points"]] == [
            (0, "P2"), (1, "P3"), (2, "P4"), (3, "P5"), (4, "P6")]
        again = await status_cli(h, "update", "--key", "voice", changes=changes)
        assert again["points"] == saved["points"] and again["last_sequence"] == saved["last_sequence"]
        # The same facts under another key consume no number and keep the statements.
        before = await status_cli(h, "status")
        unchanged = await update(h, "voice-again", changes)
        assert unchanged["changed"] == 0 and unchanged["points"] == saved["points"]
        after = await status_cli(h, "status")
        assert after["filing_position"] == before["filing_position"]
        assert after["open_points"] == [] and after["pending"] == []

        found = await points_cli(h, "--spec", SPEC)
        assert [(item["id"], item["kind"], item["text"]) for item in found] == [
            ("P2", "decision", "Count every message"), ("P3", "decision", "No loose ends")]
        assert {item["opening_words"] for item in found} == {"Five things"}
        assert found[0]["source"]["subject_id"] == "voice" and found[0]["filed_by"] == h.source[0]
        assert [item["id"] for item in await points_cli(h, "--goal", GOAL)] == ["P5"]
        by_message = await points_cli(h, "--message", json.dumps(voice))
        assert [item["home"]["kind"] for item in by_message] == ["spec", "spec", "spec", "goal", "rule"]
        assert await lookup(h, spec=SPEC, caller=desk) == found
        # Released clients refuse an unknown kind, so ideas stay out of checks and history.
        assert [item["check_id"] for item in after["current"]["checks"]] == ["links"]
        assert {item["kind"] for item in after["events"]} == {"objective", "decision", "check"}
        assert "open_points" not in await read(h, caller=OPERATOR)


@pytest.mark.asyncio
async def test_a_point_is_open_until_a_valid_statement_and_a_later_one_replaces_it(tmp_path):
    async with daemon(tmp_path) as h:
        await ready(h)
        source = await input_source(h, "ask", "Two things")
        drop = await input_source(h, "drop", "Forget that one")
        saved = await update(h, "ask", [
            {"kind": "decision", "choice": "Do it", "source": source},
            {"kind": "idea", "text": "Maybe later", "source": source}])
        decision, idea = numbers(saved)
        opened = (await read(h, caller=auth(h.source)))["open_points"]
        assert [(item["point"], item["kind"], item["text"]) for item in opened] == [
            (decision, "decision", "Do it"), (idea, "idea", "Maybe later")]
        assert opened[0]["source"]["subject_id"] == "ask"

        def filing(point, home):
            return [{"kind": "filing", "point": point, "home": home}]

        own = {"subject_kind": "publication", "subject_stream": source["subject_stream"], "subject_id": "none"}
        for home, error in (
            (spec("spec_fixture__unknown"), "thread_point_home_not_found"),
            (spec("spec_fixture__gone"), "thread_point_home_not_found"),
            ({"kind": "goal", "id": "epic_unknown"}, "thread_point_home_not_found"),
            ({"kind": "dropped"}, "thread_point_invalid"),
            ({"kind": "dropped", "source": own}, "thread_point_drop_source_invalid"),
            ({"kind": "shelf", "id": "x"}, "thread_point_invalid"),
            ({"kind": "rule", "id": " "}, "thread_point_invalid"),
        ):
            with pytest.raises(ValueError, match=error):
                await update(h, "refused", filing(decision, home))
        with pytest.raises(ValueError, match="thread_point_unavailable"):
            await update(h, "refused", filing(1, spec()))
        first = (await read(h, caller=auth(h.source)))["filing_position"]
        await update(h, "filed", filing(decision, spec()))
        second = (await read(h, caller=auth(h.source)))["filing_position"]
        assert first != second
        await update(h, "moved", filing(decision, spec(OTHER)))
        assert await lookup(h, spec=SPEC) == []
        assert [item["point"] for item in await lookup(h, spec=OTHER)] == [decision]
        dropped = await update(h, "dropped", filing(idea, {"kind": "dropped", "source": drop}))
        assert numbers(dropped) == [idea] and dropped["changed"] == 0
        assert (await read(h, caller=auth(h.source)))["open_points"] == []
        by_message = {item["point"]: item for item in await lookup(h, source=source)}
        assert by_message[idea]["home"]["source"]["subject_id"] == "drop"


@pytest.mark.asyncio
async def test_a_split_replaces_its_parent_once_and_each_child_needs_a_statement(tmp_path):
    async with daemon(tmp_path) as h:
        await ready(h)
        source = await input_source(h, "ask", "All of it")
        parent, = numbers(await update(h, "parent", [{"kind": "decision", "choice": "All", "source": source, "home": spec()}]))
        children = [{"kind": "decision", "choice": "One", "source": source, "supersedes": parent},
                    {"kind": "check", "check_id": "two", "text": "Two", "state": "open", "source": source, "supersedes": parent},
                    {"kind": "idea", "text": "Three", "source": source, "supersedes": parent}]
        made = numbers(await update(h, "split", children))
        assert numbers(await update(h, "split-again", children)) == made
        status = await read(h, caller=auth(h.source))
        assert [item["point"] for item in status["open_points"]] == made
        assert [item["choice"] for item in status["current"]["decisions"]] == ["One"]
        with pytest.raises(ValueError, match="thread_status_decision_invalid"):
            await update(h, "late", [{"kind": "idea", "text": "Four", "source": source, "supersedes": parent}])
        with pytest.raises(ValueError, match="thread_point_unavailable"):
            await update(h, "file-parent", [{"kind": "filing", "point": parent, "home": spec(OTHER)}])
        assert await lookup(h, spec=SPEC) == []
        first, *_ = await lookup(h, source=source)
        assert first["point"] == parent and first["replaced_by"] == made
        # A replaced requirement leaves the checks as well.
        await update(h, "replace-check", [{"kind": "idea", "text": "Later", "source": source, "supersedes": made[1]}])
        assert (await read(h))["current"]["checks"] == []


@pytest.mark.asyncio
async def test_a_requirement_keeps_its_number_until_its_text_changes(tmp_path):
    async with daemon(tmp_path) as h:
        await ready(h)
        source = await input_source(h, "ask", "It must open")
        repeat = await input_source(h, "repeat", "It must open, as I said")
        check = {"kind": "check", "check_id": "open", "text": "It opens", "state": "open", "source": source}
        point, = numbers(await update(h, "new", [dict(check, home=spec())]))
        assert numbers(await update(h, "met", [dict(check, state="met", source=repeat)])) == [point]
        assert (await read(h, caller=auth(h.source)))["open_points"] == []
        assert [item["point"] for item in await lookup(h, source=repeat)] == [point]
        changed, = numbers(await update(h, "text", [dict(check, text="It opens at once")]))
        assert changed > point
        assert [item["point"] for item in (await read(h, caller=auth(h.source)))["open_points"]] == [changed]
        assert await lookup(h, spec=SPEC) == []


@pytest.mark.asyncio
async def test_only_messages_after_the_pinned_start_make_points(tmp_path):
    async with daemon(tmp_path, front_desk=True) as h:
        await public_thread(h)
        await index(h)
        old = await input_source(h, "old", "Before counting")
        decision = {"kind": "decision", "choice": "Old", "source": old}
        saved = await update(h, "before", [{"kind": "objective", "text": "Goal", "source": old}, decision])
        assert saved["points"] == [] and "open_points" not in await read(h, caller=auth(h.source))
        with pytest.raises(ValueError, match="thread_point_unavailable"):
            await update(h, "before-home", [dict(decision, home=spec())])
        await enable(h)

        async def switch(value):
            await h.ledger.request("setting.set", {"name": "thread.status.enforcement.enabled", "value": value}, OPERATOR)

        await switch("off")
        between = await input_source(h, "between", "While counting is off")
        assert "pending" not in await read(h, caller=auth(h.source))
        await switch("on")
        status = await read(h, caller=auth(h.source))
        # The start did not move: the message sent while off counts, the older one still does not.
        assert [item["source"]["subject_id"] for item in status["pending"]] == ["between"]
        assert status["open_points"] == []
        await switch("off")
        saved = await update(h, "between", [{"kind": "decision", "choice": "New", "source": between}])
        assert len(numbers(saved)) == 1
        assert [item["text"] for item in (await read(h, caller=auth(h.source)))["open_points"]] == ["New"]


@pytest.mark.asyncio
async def test_neither_read_shows_a_point_without_thread_access_or_a_visible_source(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        source = await input_source(h, "ask", "Private words")
        await update(h, "filed", [{"kind": "decision", "choice": "Do it", "source": source, "home": spec()}])
        other = auth(await seat(h, "outsider"))
        for selector in ({"spec": SPEC}, {"source": source}):
            assert len(await lookup(h, **selector)) == 1
            assert len(await lookup(h, caller=desk, **selector)) == 1
            assert await lookup(h, caller=other, **selector) == []
        await untag(h, "ask")
        for selector in ({"spec": SPEC}, {"source": source}):
            for caller in (None, desk):
                assert await lookup(h, caller=caller, **selector) == []
        assert (await read(h, caller=auth(h.source)))["open_points"] == []
        for selector in ({}, {"spec": SPEC, "goal": GOAL}, {"spec": SPEC, "thread_id": h.thread}, {"spec": 7}):
            with pytest.raises(ValueError, match="thread_point_invalid"):
                await lookup(h, **selector)


@pytest.mark.asyncio
async def test_a_fact_from_a_message_that_does_not_count_never_settles_a_point(tmp_path):
    async with daemon(tmp_path, front_desk=True) as h:
        await public_thread(h)
        await index(h)
        old = await input_source(h, "old", "Before counting")
        check = {"kind": "check", "check_id": "opens", "text": "It opens", "state": "open", "source": old}
        assert (await update(h, "before", [{"kind": "objective", "text": "Goal", "source": old}, check]))["points"] == []
        await enable(h)
        source = await input_source(h, "ask", "Two things")
        point, = numbers(await update(h, "ask", [{"kind": "decision", "choice": "Do it", "source": source}]))

        async def opened():
            return [item["point"] for item in (await read(h, caller=auth(h.source)))["open_points"]]

        saved = await update(h, "swap", [{"kind": "decision", "choice": "Done before", "source": old, "supersedes": point}])
        assert saved["points"] == [] and await opened() == [point]
        # The point can still be split by facts that count.
        child, = numbers(await update(h, "again", [{"kind": "decision", "choice": "Do it now", "source": source,
                                                    "supersedes": point}]))
        assert await opened() == [child]
        # The first change of an old requirement that counts gets a number of its own.
        own, = numbers(await update(h, "met", [dict(check, state="met", source=source)]))
        assert own > child and await opened() == [child, own]
        assert numbers(await update(h, "back", [dict(check, state="met", source=old)])) == []
        assert numbers(await update(h, "met-again", [dict(check, state="met", source=source)])) == [own]
        await update(h, "file", [{"kind": "filing", "point": number, "home": spec()} for number in (child, own)])
        assert await opened() == []
        idea, = numbers(await update(h, "later", [{"kind": "idea", "text": "Later", "source": source, "supersedes": own}]))
        assert await opened() == [idea] and (await read(h))["current"]["checks"] == []


@pytest.mark.asyncio
async def test_each_message_of_a_point_is_checked_on_its_own(tmp_path):
    async with daemon(tmp_path) as h:
        await ready(h)
        first, second, gone, other = [await input_source(h, key, key) for key in ("first", "second", "gone", "other")]
        check = {"kind": "check", "check_id": "opens", "text": "It opens", "state": "open", "source": first, "home": spec()}
        shared, = numbers(await update(h, "check", [check]))
        assert numbers(await update(h, "met", [dict(check, state="met", source=second)])) == [shared]
        parent, dropped = numbers(await update(h, "ask", [
            {"kind": "decision", "choice": "Old", "source": other},
            {"kind": "idea", "text": "Maybe", "source": other, "home": {"kind": "dropped", "source": gone}}]))
        child, = numbers(await update(h, "new", [{"kind": "decision", "choice": "New", "source": gone, "supersedes": parent,
                                                  "home": spec(OTHER)}]))
        assert (await read(h, caller=auth(h.source)))["open_points"] == []
        await untag(h, "first")
        await untag(h, "gone")
        point, = await lookup(h, spec=SPEC)
        assert point["point"] == shared and point["source"] == {**second, "happened_at": point["source"]["happened_at"]}
        assert await lookup(h, source=first) == [] and await lookup(h, spec=OTHER) == []
        assert [item["point"] for item in await lookup(h, source=second)] == [shared]
        by_number = {item["point"]: item for item in await lookup(h, source=other)}
        assert by_number[dropped]["home"] == {"kind": "dropped", "source": None}
        # What nobody can see replaces nothing.
        assert set(by_number) == {parent, dropped} and "replaced_by" not in by_number[parent]
        assert [item["point"] for item in (await read(h, caller=auth(h.source)))["open_points"]] == [parent]
        await update(h, "file", [{"kind": "filing", "point": parent, "home": spec()}])
        assert (await read(h, caller=auth(h.source)))["open_points"] == []


@pytest.mark.asyncio
async def test_access_lost_while_a_page_is_built_returns_nothing(tmp_path, monkeypatch):
    import thread_points

    async with daemon(tmp_path) as h:
        await ready(h)
        source = await input_source(h, "ask", "One thing")
        await update(h, "ask", [{"kind": "decision", "choice": "Do it", "source": source, "home": spec()}])
        readable, calls = thread_points._readable, []

        def until_read(*args):
            calls.append(args)
            return len(calls) == 1 and readable(*args)
        monkeypatch.setattr(thread_points, "_readable", until_read)
        assert await lookup(h, spec=SPEC) == [] and len(calls) == 2


@pytest.mark.asyncio
async def test_more_than_one_page_of_points_can_be_read(tmp_path):
    async with daemon(tmp_path) as h:
        await ready(h)
        source = await input_source(h, "ask", "Many things")
        for part in range(3):
            await update(h, f"part-{part}", [{"kind": "idea", "text": f"Idea {part} {index}", "source": source, "home": spec()}
                                             for index in range(45)])
        for selector in ({"spec": SPEC}, {"source": source}):
            pages = [await h.ledger.request("thread.points", selector, auth(h.source))]
            while pages[-1]["next"]:
                pages.append(await h.ledger.request("thread.points", {**selector, "after": pages[-1]["next"]}, auth(h.source)))
            assert [len(page["points"]) for page in pages] == [100, 35]
            assert [item["point"] for page in pages for item in page["points"]] == list(range(2, 137))
            assert await points_cli(h, "--spec", SPEC, "--after", pages[0]["next"]) == pages[1]["points"]
        for after in (h.thread, h.thread + ":0", "thr-" + "0" * 32 + ":1", 7):
            with pytest.raises(ValueError, match="thread_point_invalid"):
                await lookup(h, spec=SPEC, after=after)


@pytest.mark.asyncio
async def test_a_page_marker_tells_nothing_to_a_reader_without_access(tmp_path):
    async with daemon(tmp_path) as h:
        await ready(h)
        source = await input_source(h, "ask", "Two things")
        await update(h, "ask", [{"kind": "idea", "text": text, "source": source, "home": spec()} for text in ("One", "Two")])
        stranger = auth(await seat(h, "stranger"))
        unrelated = {**source, "subject_id": "unrelated"}
        for selector in ({"spec": SPEC}, {"source": source}, {"spec": OTHER}, {"source": unrelated}):
            assert await lookup(h, caller=stranger, **selector) == []
            for thread in (h.thread, "thr-" + "0" * 32):
                with pytest.raises(ValueError, match="^thread_point_invalid$"):
                    await lookup(h, caller=stranger, after=thread + ":1", **selector)
        assert len(await lookup(h, spec=SPEC, after=h.thread + ":1")) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("size", "hidden", "expected"), [
    (2, 1, [([0], 0), ([2], None)]), (1, 0, [([1], 1), ([2], None)]), (1, None, [([], None)])])
async def test_the_next_marker_follows_the_last_access_check(tmp_path, monkeypatch, size, hidden, expected):
    """The reader loses one message, or the thread, after the page was built."""
    import thread_points

    async with daemon(tmp_path) as h:
        await ready(h)
        points = []
        for key in ("first", "second", "third"):
            source = await input_source(h, key, key)
            points += numbers(await update(h, key, [{"kind": "decision", "choice": key, "source": source, "home": spec()}]))
        monkeypatch.setattr(thread_points, "PAGE_SIZE", size)
        visible, calls = thread_points.visible, []

        def until_read(*args, **kwargs):
            calls.append(args)
            return [point for point in visible(*args, **kwargs) if len(calls) == 1
                    or hidden is not None and point["point"] != points[hidden]]
        monkeypatch.setattr(thread_points, "visible", until_read)
        selector = {"spec": SPEC}
        for found, last in expected:
            page = await h.ledger.request("thread.points", selector, auth(h.source))
            following = None if last is None else f"{h.thread}:{points[last]}"
            assert ([item["point"] for item in page["points"]], page["next"]) == ([points[index] for index in found], following)
            selector["after"] = following


@pytest.mark.asyncio
async def test_an_earlier_daemon_cannot_move_the_start(tmp_path):
    import thread_status
    import thread_status_enforcement as enforcement
    import thread_tags as tags

    async with daemon(tmp_path) as h:
        await ready(h)
        source = await input_source(h, "ask", "One thing")
        await update(h, "ask", [{"kind": "decision", "choice": "Do it", "source": source}])
        await input_source(h, "unsaved", "Not saved")

        async def state():
            status = await read(h, caller=auth(h.source))
            start = await h.store.read_feature(enforcement.cutoff)
            return start, status["pending"], status["open_points"], status["filing_position"]

        before = await state()
        assert [len(part) for part in before[1:3]] == [1, 1]

        def enabled_by_the_release_before(conn):
            with conn:
                moved = {"saved_at": tags.timestamp(), "frontier": thread_status._frontier(conn)}
                assert moved["frontier"] != before[0]["frontier"]
                conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                             (enforcement.ACTIVATION, json.dumps(moved)))
        await h.store.submit(enabled_by_the_release_before)
        assert await state() == before

        # A start that only the earlier daemon recorded is pinned at the first boot.
        def upgraded(conn):
            with conn:
                conn.execute("DELETE FROM kv WHERE k=?", (enforcement.START,))
                enforcement.initialize(conn)
                return enforcement.cutoff(conn)
        assert (await h.store.submit(upgraded))["saved_at"] > before[0]["saved_at"]


def fold_before_ideas(records):
    """The reader released before points, which takes every kind it does not know for a decision."""
    checks, decisions = {}, {}
    for record in records:
        if record["kind"] == "check":
            checks[record["check_id"]] = record
        elif record["kind"] not in ("objective", "progress"):
            decisions[record["sequence"]] = record
    return checks, decisions


@pytest.mark.asyncio
async def test_an_earlier_reader_keeps_every_number_and_shows_no_new_decision(tmp_path):
    import thread_status

    async with daemon(tmp_path) as h:
        await ready(h)
        source = await input_source(h, "ask", "Two things")
        decision, idea = numbers(await update(h, "ask", [
            {"kind": "decision", "choice": "Real", "source": source, "home": spec()},
            {"kind": "idea", "text": "Later", "source": source, "home": spec()}]))
        records, _ = await h.store.read_feature(lambda conn: thread_status._history(conn, h.thread))
        checks, decisions = fold_before_ideas(records)
        assert list(decisions) == [decision] and [item["text"] for item in checks.values()] == ["Later"]
        # The earlier writer continues after the last stored record, so no number is used twice.
        assert records[-1]["sequence"] == idea
        columns = await h.store.read_feature(lambda conn: [row[1] for row in conn.execute(
            "PRAGMA table_info(v2_thread_status_batches)")])
        assert len(columns) == 10
