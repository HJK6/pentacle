"""Thread rollback with unanswered messages, retries and deferred filing."""
import json
import shlex
from types import SimpleNamespace

import pytest

import thread_tags as tags
from test_assistant_batched_replies import (
    classify_args, correct_args, daemon, deferred_rows, enable_enforcement, land, publication_count, query,
)
from test_assistant_owed import ROOT, auth, reply
from test_thread_brief import GOAL, LANE, MEMBER, OPERATOR, Questions, seed_brief
from test_thread_publish_tags import require_tags, run
from test_thread_registry import BASE as OFF, ENABLED as ON, configure, opened


LANE_TAG = "lane:" + LANE


def set_kinds(cli, kinds):
    assert cli("thread-ledger", "setting", "set", tags.KINDS, kinds, "--json")["value"] == kinds


def open_thread(cli, title):
    result = cli("thread-ledger", "thread", "open", "--title", title, "--json")
    assert result["state"] == "open"
    return result["thread_id"]


def tag_rows(root):
    return query(root, "SELECT * FROM v2_thread_tags ORDER BY id")


def assert_refused(root, cli, command, code):
    def snapshot():
        return tag_rows(root), query(root, "SELECT * FROM v2_assistant_classification_passes")

    before = snapshot()
    assert cli(*command, expected=1)["error_code"] == code
    assert snapshot() == before


def final_command(group):
    return [*shlex.split(group["final_command"])[1:-1], "Answer to " + ", ".join(group["members"])]


def assert_filed_once(root, result, members, expected_tags):
    # A combined reply has one receipt per original input and one visible, tagged publication.
    receipts = query(root, "SELECT reply_to_message_id, publication_key, merged_into_event_id "
                           "FROM v2_assistant_composite_publications WHERE event_id=? "
                           "ORDER BY reply_to_message_id", (result["event_id"],))
    assert [r["reply_to_message_id"] for r in receipts] == members
    assert receipts[0]["publication_key"] == result["publication_key"]
    assert [r["merged_into_event_id"] for r in receipts] == [None] + [result["event_id"]] * (len(members) - 1)
    episodes = query(root, "SELECT subject_id, target_kind, target_id, retired_at FROM v2_thread_tags "
                           "WHERE subject_kind='publication' AND subject_id IN "
                           "(SELECT publication_key FROM v2_assistant_composite_publications WHERE event_id=?)",
                     (result["event_id"],))
    assert all(row["subject_id"] == result["publication_key"] and row["retired_at"] is None for row in episodes)
    assert sorted(tags.tag_text((row["target_kind"], row["target_id"])) for row in episodes) == expected_tags


def test_switched_off_corrections_and_replies(tmp_path):
    with daemon(tmp_path) as (state, cli):
        cli("thread-ledger", "setting", "set", tags.REQUIRED, "on", "--json")
        enable_enforcement(cli)
        set_kinds(cli, ON)
        identity = open_thread(cli, "First")
        first, second = "thread:" + identity, "thread:" + open_thread(cli, "Second")
        assert first != second
        dispatch = {i: land(state, tmp_path, i) for i in "ABCDE"}
        original = {i: {"tags": ["idea", first]} for i in "ABCD"}
        original["E"] = {"tags": ["idea"]}
        classify = classify_args(dispatch["A"], "ideas", original)
        saved = cli(*classify)
        assert saved["status"] == "committed" and saved["pass"]["revision"] == 1
        set_kinds(cli, OFF)
        for command in (
            ["thread", "open", "--title", "Third"], ["thread", "rename", identity, "--title", "Changed"],
            ["thread", "park", identity], ["thread", "reopen", identity], ["thread", "finish", identity],
            ["thread", "show", identity], ["thread", "list"], ["timeline", "--thread", identity],
        ):
            assert cli("thread-ledger", *command, "--json", expected=1)["error_code"] == "thread_disabled"

        def correct(member, targets, revision):
            return correct_args(dispatch["A"], "ideas", {member: {"tags": targets}}, revision)

        def tag(action, member, target):
            return ["thread-ledger", "tag", action, "--subject", "operator_message:" + member,
                    "--tag", target, "--json"]

        retained = ["idea", LANE_TAG, first]
        add_lane = correct("A", retained, 1)
        assert cli(*add_lane)["pass"]["revision"] == 2
        assert_refused(tmp_path, cli, add_lane, "assistant_classify_revision_conflict")
        cli(*tag("add", "C", LANE_TAG))
        stored, = query(tmp_path, "SELECT classification_json FROM v2_assistant_classification_passes")
        expected = original | {"A": {"tags": retained}, "C": {"tags": retained}}
        assert stored["classification_json"] == json.dumps(expected, sort_keys=True, separators=(",", ":"))
        cli(*tag("remove", "B", first))
        revised = cli(*correct("D", ["idea"], 4))["pass"]
        assert revised["revision"] == 5
        assert revised["classification"] == {
            i: {"tags": retained if i in "AC" else ["idea"]} for i in "ABCDE"
        }

        for member, targets in (("A", ["idea", LANE_TAG, second]), ("A", [*retained, second]),
                                ("D", ["idea", first]), ("E", ["idea", first])):
            assert_refused(tmp_path, cli, correct(member, targets, 5), "assistant_classify_tags_invalid")
        # A valid change on A cannot lend its retained thread to E in the same request.
        mixed = {"A": {"tags": ["idea", first]}, "E": {"tags": ["idea", first]}}
        assert_refused(tmp_path, cli, correct_args(dispatch["A"], "ideas", mixed, 5), "assistant_classify_tags_invalid")
        for member, target in (("A", second), ("A", first), ("D", first), ("E", first)):
            assert_refused(tmp_path, cli, tag("add", member, target), "thread_tag_invalid")
        assert_refused(tmp_path, cli, tag("remove", "B", first), "thread_tag_invalid")

        # Replaying the original request recovers the corrected pass without restoring removed tags.
        replay = cli(*classify)
        assert replay["status"] == "replayed" and replay["receipt"] == saved["receipt"]
        assert replay["pass"] == revised
        pending = cli("assistant", "pending-replies", "--dispatch-id", dispatch["A"])["unfinished_pass"]
        groups = {tuple(g["members"]): g for g in pending["reply_sets"]}
        assert set(groups) == {("A", "C"), ("B", "D", "E")}
        inputs = tag_rows(tmp_path)
        assert sorted((r["subject_id"], tags.tag_text((r["target_kind"], r["target_id"])),
                       r["retired_at"] is not None) for r in inputs) == sorted(
            [(i, "idea", False) for i in "ABCDE"] +
            [(i, first, i in "BD") for i in "ABCD"] +
            [(i, LANE_TAG, False) for i in "AC"])
        for members, expected in [(["A", "C"], retained), (["B", "D", "E"], ["idea"])]:
            group = groups[tuple(members)]
            assert group["tags"] == expected
            command = final_command(group)
            result = cli(*command)
            assert result["reply_to_message_ids"] == members and result["tags"] == expected
            retry = cli(*command)
            assert retry["duplicate"] and retry["event_id"] == result["event_id"]
            assert_filed_once(tmp_path, result, members, expected)
        assert publication_count(tmp_path) == 5
        corrected = tag_rows(tmp_path)
        assert [row for row in corrected if row["subject_kind"] == "operator_message"] == inputs
        assert cli("thread-ledger", "rebuild", "--json")["missing"] == {}
        assert tag_rows(tmp_path) == corrected

        fresh = land(state, tmp_path, "fresh")
        assert_refused(tmp_path, cli, classify_args(fresh, "fresh", {"fresh": {"tags": [first]}}),
                       "assistant_classify_tags_invalid")
        set_kinds(cli, ON)
        entries = cli("thread-ledger", "timeline", "--thread", identity, "--json")["entries"]
        assert sorted(r["subject_id"] for r in entries if r["entry_kind"] == "operator_message") == ["A", "C"]
        assert [r["detail"] for r in entries if r["entry_kind"] == "thread_event"] == ["opened"]
        threads = cli("thread-ledger", "thread", "list", "--json")["threads"]
        assert sorted((t["title"], t["state"]) for t in threads) == [("First", "open"), ("Second", "open")]


def test_deferred_retained_reply_filed_once(tmp_path):
    with daemon(tmp_path) as (state, cli):
        enable_enforcement(cli)
        set_kinds(cli, ON)
        thread = "thread:" + open_thread(cli, "Deferred")
        d = land(state, tmp_path, "A")
        land(state, tmp_path, "C")
        cli(*classify_args(d, "batch", {i: {"tags": ["idea", thread]} for i in "AC"}))
        set_kinds(cli, OFF)
        retained = ["idea", LANE_TAG, thread]
        cli(*correct_args(d, "batch", {i: {"tags": retained} for i in "AC"}))
        group, = cli("assistant", "pending-replies", "--dispatch-id", d)["unfinished_pass"]["reply_sets"]
        command = final_command(group)
        inputs = tag_rows(tmp_path)
    with daemon(tmp_path, ledger_fail=True) as (_, cli):
        result = cli(*command)
        assert result["reply_to_message_ids"] == ["A", "C"] and result["deferred_pending"] == 1
        assert cli(*command)["duplicate"]
        deferred, = deferred_rows(tmp_path)
        assert deferred["publication_key"] == result["publication_key"] and deferred["filed_at"] is None
        assert json.loads(deferred["tags_json"]) == retained
        assert tag_rows(tmp_path) == inputs
    with daemon(tmp_path) as (_, cli):
        retry = cli(*command)
        assert retry["duplicate"] and retry["event_id"] == result["event_id"]
        assert retry["deferred_pending"] == 0
        filed, = deferred_rows(tmp_path)
        assert filed["filed_at"] is not None
        assert_filed_once(tmp_path, result, ["A", "C"], retained)
        assert publication_count(tmp_path) == 2
        assert [r for r in tag_rows(tmp_path) if r["subject_kind"] == "operator_message"] == inputs


@pytest.mark.parametrize("other", ["goal:" + GOAL, LANE_TAG])
def test_only_live_threads_get_an_exception_before_writes(tmp_path, other):
    async def body(h):
        await require_tags(h)
        ledger = h.ledger
        await configure(h)
        route = await h.route("input")
        first = "thread:" + await opened(h, "First")
        second = "thread:" + await opened(h, "Second")
        request = {"request_id": "pair", "dispatch_id": route["dispatch_id"], "_auth_context": auth(h)}
        initial = {"input": {"tags": [first, second, other]}}
        await h.composite.classify(request | {"inputs": initial}, actor_stream_id=ROOT)
        await configure(h, "idea")
        correction = request | {"correct": True, "expected_revision": 1}
        subject = {"subject": "operator_message:input"}

        # total_changes includes rolled-back writes, so this detects validation after mutation.
        before = await h.store.submit(lambda conn: conn.total_changes)
        with pytest.raises(ValueError, match="assistant_classify_tags_invalid"):
            await h.composite.classify(correction | {"inputs": initial}, actor_stream_id=ROOT)
        with pytest.raises(ValueError, match="assistant_classify_tags_invalid"):
            await ledger.request("tag.add", subject | {"tag": "idea"}, OPERATOR)
        assert await h.store.submit(lambda conn: conn.total_changes) == before

        keep = {"input": {"tags": [first, second]}}
        revised = await h.composite.classify(correction | {"inputs": keep}, actor_stream_id=ROOT)
        assert revised["pass"]["revision"] == 2
        await ledger.request("tag.remove", subject | {"tag": first}, OPERATOR)
        with pytest.raises(ValueError, match="assistant_classify_tags_invalid"):
            await h.composite.classify(correction | {"expected_revision": 3, "inputs": keep}, actor_stream_id=ROOT)
        with pytest.raises(ValueError, match="thread_tag_none_reason_required"):
            await ledger.request("tag.remove", subject | {"tag": second}, OPERATOR)
        reason = "No remaining topic"
        await ledger.request("tag.remove", subject | {"tag": second, "none_reason": reason}, OPERATOR)
        pending = (await h.composite.pending_replies(request, actor_stream_id=ROOT))["unfinished_pass"]
        assert pending["revision"] == 4
        assert pending["classification"] == {"input": {"tags": ["none"], "none_reason": reason}}

    run(tmp_path, body)


@pytest.mark.parametrize("kinds", [OFF, ON])
def test_goal_lane_briefs_and_required_tags(tmp_path, kinds):
    async def body(h):
        await h.store.submit(seed_brief)
        await require_tags(h)
        ledger = h.ledger
        ledger.server = SimpleNamespace(notify=SimpleNamespace(_db=Questions()))
        await configure(h)
        identity = await opened(h, "Work")
        await configure(h, kinds)
        route = await h.route("work")
        with pytest.raises(ValueError, match="assistant_publish_tags_required"):
            await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        targets = ["goal:" + GOAL, LANE_TAG]
        if kinds == ON:
            targets.append("thread:" + identity)
        else:
            with pytest.raises(ValueError, match="assistant_publish_tags_invalid"):
                await h.composite.publish(reply(h, route, tags=[*targets, "thread:" + identity]), actor_stream_id=ROOT)
        result = await h.composite.publish(reply(h, route, tags=targets), actor_stream_id=ROOT)
        assert result["tags"] == targets
        for target in ({"goal": GOAL}, {"lane": LANE}):
            rows = (await ledger.request("timeline", target, OPERATOR))["entries"]
            assert sorted(r["subject_id"] for r in rows) == sorted(["work", result["publication_key"]])
            brief = (await ledger.request("brief", target, OPERATOR))["text"]
            assert "operator_message:work" in brief and "publication:" + result["publication_key"] in brief
            assert "question-one" in brief and identity not in brief

        subject = {"subject": "operator_message:work"}
        for tag in targets[1:]:
            await ledger.request("tag.remove", subject | {"tag": tag}, OPERATOR)
        last = subject | {"tag": targets[0]}
        with pytest.raises(ValueError, match="thread_tag_none_reason_required"):
            await ledger.request("tag.remove", last, OPERATOR)
        row = (await ledger.request("tag.remove", last | {"none_reason": "No match"}, OPERATOR))["episode"]
        assert (row["target_kind"], row["none_reason"]) == ("none", "No match")

    run(tmp_path, body)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_placement_stays_with_sender_across_switch(tmp_path):
    from test_assistant_composite_addressing import SEAT_A, _run
    from test_thread_peer_ingress import setup_filing

    async def body(h):
        ledger, filing = await setup_filing(h)
        expected = set()
        for name, kinds in (("enabled", ON), ("disabled", OFF)):
            await ledger.request("setting.set", {"name": tags.KINDS, "value": kinds}, OPERATOR)
            assert (await h.tell(tell_id=name))["submission_confirmed"]
            await filing.tick()
            if kinds == ON:
                thread = await ledger.request("thread.open", {"title": "Assignment"}, OPERATOR)
                await ledger.request("tag.add", {"subject": "tell:tell:enabled", "stream": SEAT_A,
                                                 "tag": "thread:" + thread["thread_id"]}, OPERATOR)
            expected.add("tell:" + name)
            for target in ({"goal": GOAL}, {"lane": LANE}):
                rows = (await ledger.request("timeline", target | {"kind": "tell"}, OPERATOR))["entries"]
                assert {r["subject_id"] for r in rows} == expected
                for row in rows:
                    assert row["pointer"]["placement"] == {
                        "work_item": MEMBER, "goal": GOAL, "lane": LANE, "basis": "sender_assignment", "unknown": None,
                    }

    _run(tmp_path, body, front_desk=True)
