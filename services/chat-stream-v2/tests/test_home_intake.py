"""Protected Home intake: decisions on the classify map, the writer's final guard and the desk RPC."""
import json

import pytest

from sessions import VerbError

from test_assistant_home_protection import COMPOSITE_CHAT, SEAT_A, SEAT_B, input_row, rpc, seat
from test_home_idea_chat import FIX, START, SWITCH, home, planner

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
CHOICES = (START, FIX, dict(kind="continue", reference="message:m0"), dict(kind="no_action"))


def error(result):
    return result.get("error_code", "")


def body(result):
    return {k: v for k, v in result.items() if k != "request_id"}


async def pending(desk, dispatch):
    return await desk("assistant.pending-replies", dispatch_id=dispatch)


async def saved(h):
    return await h.store.read_feature(lambda c: [dict(r) for r in c.execute(
        "SELECT input_id,claimed_at,stopped,completed_at,withdrawal FROM v2_home_discussions ORDER BY input_id")])


def test_missing_home_decision_is_refused(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await pending(desk, dispatch))["home_decisions_required"] == ["m0"]
        assert error(await classify(None)) == "home_decision_required"
        assert (await pending(desk, dispatch))["unfinished_pass"] is None
        assert not await saved(h)
    home(tmp_path, monkeypatch, check)


def test_decision_required_and_atomic(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        for bad in (None, {}, dict(FIX, reason=" "), dict(FIX, reason="a\nb"), dict(FIX, reason="x" * 201),
                    dict(FIX, extra=True), dict(kind="continue", reference="message:unknown"),
                    dict(kind="continue", reference="message:m1"), dict(kind="continue", reference="thread:unknown"),
                    dict(kind="no_action", reason="ignored"), dict(kind="no_work"),
                    dict(START, quotes=["Green", "Blue 🌊"]), dict(START, quotes=["changed"]), dict(START, quotes=["e"]),
                    dict(START, quotes=[]), dict(START, whole=True), dict(START, whole=False),
                    dict(START, attachment_ids=["forged"]), {k: v for k, v in START.items() if k != "attachment_ids"},
                    {k: v for k, v in START.items() if k != "title"}, dict(START, title="x" * 201),
                    dict(START, title="a\nb"), dict(START, summary="private")):
            result = await classify(FIX, bad)
            assert error(result).startswith("home_decision_"), (bad, result)
        assert (await pending(desk, dispatch))["unfinished_pass"] is None and not await saved(h)
        assert (await classify(FIX, dict(kind="continue", reference="message:m0")))["status"] == "committed"
        assert not await saved(h)
        assert (await publish(reply_to_message_ids=["m0", "m1"]))["event_id"]
    home(tmp_path, monkeypatch, check, count=2)


def test_all_choices_store_one_duty_and_replay_by_intent(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await pending(desk, dispatch))["home_decisions_required"] == ["m0", "m1", "m2", "m3"]
        committed = await classify(*CHOICES)
        assert committed["status"] == "committed", committed
        view = committed["pass"]["classification"]
        assert [view[f"m{i}"]["home_decision"] for i in range(4)] == list(CHOICES)
        assert not any("source" in entry for entry in view.values())
        assert committed["receipt"]["classification"] == view
        assert [row["input_id"] for row in await saved(h)] == ["m0"]
        assert "home_decisions_required" not in await pending(desk, dispatch)
        # A retry replays the same intent even after the switch turns off.
        assert (await classify(*CHOICES))["status"] == "replayed"
        assert (await rpc(h, "setting.set", name=SWITCH, value="off"))["value"] == "off"
        assert (await classify(*CHOICES))["status"] == "replayed"
        assert error(await classify(FIX, *CHOICES[1:])) == "assistant_classify_conflict"
    home(tmp_path, monkeypatch, check, count=4)


def test_disabled_mode_keeps_the_existing_wire_shape(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert "home_decisions_required" not in await pending(desk, dispatch)
        assert error(await classify(START)) == "assistant_classify_tags_invalid"
        assert (await classify(None))["status"] == "committed"
        # A legacy pass stays legacy after enabling, and its retry still replays.
        assert (await rpc(h, "setting.set", name=SWITCH, value="enforce"))["value"] == "enforce"
        assert (await classify(None))["status"] == "replayed"
        assert (await classify(None, revision=1))["status"] == "corrected"
        assert error(await classify(START, revision=1)) == "home_decision_required"
        assert not await saved(h)
        assert (await publish())["event_id"]
    home(tmp_path, monkeypatch, check, enabled=False)


@pytest.mark.parametrize("group", [False, True])
def test_guard_start_final_before_and_after_ack(tmp_path, monkeypatch, group):
    async def check(h, desk, dispatch, classify, publish):
        decisions = (FIX, START) if group else (START,)
        assert (await classify(*decisions))["status"] == "committed"
        batch = dict(reply_to_message_ids=["m0", "m1"]) if group else {}
        assert error(await publish(**batch)) == "home_discussion_ack_required"
        assert (await publish(True, **batch))["event_id"]
        assert error(await publish(**batch)) == "home_discussion_open_required"
        assert error(await classify(*decisions, revision=1)) == "assistant_classify_correction_member_answered"
        if group:
            # The other member finishes separately and the Start stays reserved.
            assert (await publish())["event_id"]
            second = (await input_row(h, "m1"))["dispatch_id"]
            final = await desk("assistant.publish", request_id="publish:" + second, composite_stream_id=COMPOSITE_CHAT,
                               dispatch_id=second, reply_to_message_id="m1", response_state="final",
                               publish_kind="prose", message="Finished.", owes="none")
            assert error(final) == "home_discussion_open_required"
        assert (await rpc(h, "setting.set", name=SWITCH, value="off"))["value"] == "off"
        if group:
            assert (await desk("assistant.publish", request_id="publish:" + second, composite_stream_id=COMPOSITE_CHAT,
                               dispatch_id=second, reply_to_message_id="m1", response_state="final",
                               publish_kind="prose", message="Finished.", owes="none"))["event_id"]
        else:
            assert (await publish(**batch))["event_id"]
    home(tmp_path, monkeypatch, check, count=2 if group else 1)


def test_early_result_is_guarded_like_a_final(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await classify(START))["status"] == "committed"
        assert (await publish(True))["event_id"]

        def report(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_terminal_reports VALUES
                    ('done',?,'lane-fixture',?,?,?,'digest','2026-12-23T08:00:00Z')""",
                             (COMPOSITE_CHAT, dispatch, SEAT_A, h.gen[SEAT_A]))
        await h.store.submit(report)
        result = dict(request_id="result:" + dispatch, composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                      reply_to_message_id="m0", publish_kind="result", message="Done.", evidence_refs=["done"])
        assert error(await desk("assistant.publish", **result)) == "home_discussion_open_required"
        assert (await rpc(h, "setting.set", name=SWITCH, value="off"))["value"] == "off"
        assert (await desk("assistant.publish", **result))["event_id"]
    home(tmp_path, monkeypatch, check)


def test_tag_only_edits_keep_the_decision_and_idea(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await classify(START))["status"] == "committed"
        tags = (await pending(desk, dispatch))["unfinished_pass"]["classification"]["m0"]["tags"]
        home_tag = next(t for t in tags if t.startswith("thread:"))
        correct = dict(dispatch_id=dispatch, request_id="classify:" + dispatch, correct=True)
        refused = await desk("assistant.classify", inputs={"m0": {"tags": [home_tag]}}, expected_revision=1, **correct)
        assert error(refused) == "home_decision_start_invalid"
        corrected = await desk("assistant.classify", inputs={"m0": {"tags": [home_tag, "idea", "issue"]}},
                               expected_revision=1, **correct)
        assert corrected["pass"]["classification"]["m0"]["home_decision"] == START, corrected
        assert (await rpc(h, "setting.set", name=SWITCH, value="off"))["value"] == "off"
        refused = await desk("assistant.classify", inputs={"m0": {"tags": [home_tag]}}, expected_revision=2, **correct)
        assert error(refused) == "home_decision_start_invalid"
        # Ledger tag edits cannot reach a protected Home input at all.
        with pytest.raises(VerbError, match="thread_subject_not_found"):
            await rpc(h, "tag.remove", subject="operator_message:m0", tag="idea")
        kept = await desk("assistant.classify", inputs={"m0": {"tags": [home_tag, "idea"]}}, expected_revision=2,
                          **correct)
        assert kept["pass"]["classification"]["m0"]["home_decision"] == START, kept
    home(tmp_path, monkeypatch, check)


def test_correction_before_ack_moves_the_duty(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await classify(START))["status"] == "committed" and len(await saved(h)) == 1
        assert (await classify(FIX, revision=1))["status"] == "corrected"
        assert not await saved(h)
        assert (await classify(START, revision=2))["status"] == "corrected"
        assert len(await saved(h)) == 1
        assert error(await classify(dict(START, quotes=["e"]), revision=3)) == "home_decision_quote_invalid"
    home(tmp_path, monkeypatch, check)


def test_about_links_stay_independent(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        route = await input_row(h, "m0")
        home_id = json.loads(route["route_json"])["home_thread_id"]
        inputs = {"m0": {"tags": ["thread:" + home_id, "idea"], "home_decision": START, "about_thread_ids": []}}
        committed = await desk("assistant.classify", dispatch_id=dispatch, request_id="classify:" + dispatch,
                               inputs=inputs)
        assert committed["status"] == "committed", committed
        assert "about_thread_ids" not in committed["pass"]["classification"]["m0"]
        about = await desk("assistant.pending-replies", composite_stream_id=COMPOSITE_CHAT, about_id="m0")
        assert about.get("revision") == 1 and about["about_thread_ids"] == [], about
    home(tmp_path, monkeypatch, check)


def test_open_discussion_rpc_scope(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert error(await desk("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)
                     ) == "home_discussion_not_pending"
        assert (await classify(START))["status"] == "committed"
        info = await pending(desk, dispatch)
        # Before acknowledgment the ordinary reply set's exact ack command applies, never a launch.
        assert info["home_handoffs"] == [dict(input_id="m0", dispatch_id=dispatch, revision=1, missing="acknowledgment",
                                              thread_id=None, receipt_id=None, failure=None)]
        [group] = info["unfinished_pass"]["reply_sets"]
        assert "--response-state acknowledged" in group["ack_command"] and "--reply-set" in group["ack_command"]
        for bad in (dict(expected_revision=0), dict(expected_revision="1"), dict(expected_revision=1, delivered=True),
                    dict(expected_revision=1, withdraw="message:m0")):
            assert error(await desk("assistant.open-discussion", dispatch_id=dispatch, **bad)
                         ) == "home_discussion_request_invalid", bad
        assert error(await desk("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)
                     ) == "home_discussion_ack_required"
        async with seat(h, SEAT_B) as other:
            refused = await other("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)
            assert error(refused) == "home_discussion_unauthorized", refused
            assert "home_handoffs" not in await other("assistant.pending-replies", dispatch_id=dispatch)
        assert (await publish(True))["event_id"]
        [item] = (await pending(desk, dispatch))["home_handoffs"]
        assert item["missing"] == "start" and item["command"] == (
            f"agent-orch assistant open-discussion --dispatch-id {dispatch} --expected-revision 1"), item
        assert error(await desk("assistant.open-discussion", dispatch_id=dispatch, expected_revision=2)
                     ) == "assistant_classify_revision_conflict"
        assert not any(row["claimed_at"] for row in await saved(h))
    home(tmp_path, monkeypatch, check)


def test_withdrawal_releases_only_with_a_later_operator_reference(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await classify(START, FIX))["status"] == "committed"
        withdraw = dict(dispatch_id=dispatch, expected_revision=1, withdraw="message:m1",
                        reason="The operator cancelled the idea.")
        assert error(await desk("assistant.open-discussion", **withdraw)) == "home_discussion_ack_required"
        assert (await publish(True, reply_to_message_ids=["m0", "m1"]))["event_id"]
        for bad, code in ((dict(withdraw, withdraw="message:m0"), "home_decision_reference_invalid"),
                          (dict(withdraw, withdraw="thread:x"), "home_decision_reference_invalid"),
                          (dict(withdraw, reason="a\nb"), "home_decision_line_invalid"),
                          (dict(withdraw, expected_revision=2), "assistant_classify_revision_conflict")):
            assert error(await desk("assistant.open-discussion", **bad)) == code, bad
        done = await desk("assistant.open-discussion", **withdraw)
        assert done.get("withdrawn") is True, done
        assert body(await desk("assistant.open-discussion", **withdraw)) == body(done)
        assert error(await desk("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)
                     ) == "home_discussion_not_pending"
        [row] = await saved(h)
        assert row["stopped"] == "withdrawn" and json.loads(row["withdrawal"])["reference"] == "message:m1"
        assert "home_handoffs" not in await pending(desk, dispatch)
        assert (await publish())["event_id"]
    home(tmp_path, monkeypatch, check, count=2)


def test_manual_opening_through_the_desk_rpc(tmp_path, monkeypatch):
    from test_thread_direct import native_event

    async def check(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        assert (await classify(START))["status"] == "committed"
        assert (await publish(True))["event_id"]
        opened = await desk("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)
        assert opened.get("receipt_id") and opened["link"].endswith(opened["thread_id"]), opened
        assert body(await desk("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)) == body(opened)
        assert pane.created == 1 and h.inputs_at(opened["chat"]["stream_id"]) == 1
        [item] = (await pending(desk, dispatch))["home_handoffs"]
        assert item["missing"] == "answer" and item["thread_id"] == opened["thread_id"]
        assert error(await publish(message="An unrelated answer.")) == "home_discussion_answer_required"
        await native_event(h, opened["chat"]["stream_id"], "Consider blue.", "assistant", "opening-answer")
        await h.filing.tick()
        [item] = (await pending(desk, dispatch))["home_handoffs"]
        assert item["missing"] == "linked_final" and opened["link"] in item["final_message"]
        assert error(await publish(message=item["final_message"] + " Also red.")) == "home_discussion_answer_required"
        assert (await publish(message=item["final_message"]))["event_id"]
        assert "home_handoffs" not in await pending(desk, dispatch)
        assert (await saved(h))[0]["completed_at"]
    home(tmp_path, monkeypatch, check)


def test_rebound_desk_reads_only_the_home_handoff(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await classify(START))["status"] == "committed"
        assert (await publish(True))["event_id"]
        await h.move_to_b()
        async with seat(h, SEAT_B) as successor:
            info = await successor("assistant.pending-replies", dispatch_id=dispatch)
            [item] = info.get("home_handoffs", [None])
            assert item and item["input_id"] == "m0" and item["missing"] == "start", info
            # Only the pass owner or its host-transfer successor may start the launch.
            assert item["blocked"] == "owner_unavailable" and "command" not in item, item
            opened = await successor("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)
            assert error(opened) == "assistant_dispatch_actor_unverified", opened
            # The lookup discloses no ordinary pass and grants no publication.
            assert not {"unfinished_pass", "finals_open_passes", "pending_inputs", "classify_command"} & info.keys()
            final = await successor("assistant.publish", request_id="publish:" + dispatch,
                                    composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                                    reply_to_message_id="m0", response_state="final", publish_kind="prose",
                                    message="Finished.", owes="none")
            assert error(final) and "event_id" not in final, final
        assert "home_handoffs" not in await pending(desk, dispatch)
    home(tmp_path, monkeypatch, check)


def test_two_starts_share_one_ack_and_close_separately(tmp_path, monkeypatch):
    from test_thread_direct import native_event

    async def check(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        second = (await input_row(h, "m1"))["dispatch_id"]
        assert (await classify(START, dict(START, title="Explore greens", quotes=["Green"])))["status"] == "committed"
        assert (await publish(True, reply_to_message_ids=["m0", "m1"]))["event_id"]
        opened = [await desk("assistant.open-discussion", dispatch_id=d, expected_revision=1)
                  for d in (dispatch, second)]
        assert pane.created == 2 and opened[0]["thread_id"] != opened[1]["thread_id"], opened
        for i, result in enumerate(opened):
            await native_event(h, result["chat"]["stream_id"], f"Answer {i}", "assistant", f"answer-{i}")
        await h.filing.tick()
        finals = []
        for d in (dispatch, second):
            [item] = (await pending(desk, d))["home_handoffs"]
            assert item["missing"] == "linked_final", item
            finals.append(item["final_message"])
        assert error(await publish(message=finals[0], reply_to_message_ids=["m0", "m1"])
                     ) == "home_discussion_answer_required"
        assert error(await publish(message=finals[1])) == "home_discussion_answer_required"
        first = await publish(message=finals[0])
        assert first["event_id"], first
        replay = await publish(message=finals[0])
        assert replay["event_id"] == first["event_id"], replay
        later = await desk("assistant.publish", request_id="publish:" + second, composite_stream_id=COMPOSITE_CHAT,
                           dispatch_id=second, reply_to_message_id="m1", response_state="final",
                           publish_kind="prose", message=finals[1], owes="none")
        assert later["event_id"] and later["event_id"] != first["event_id"], later
        assert all(row["completed_at"] for row in await saved(h))
        assert pane.created == 2 and all(h.inputs_at(r["chat"]["stream_id"]) == 1 for r in opened)
    home(tmp_path, monkeypatch, check, count=2)


@pytest.mark.parametrize("status", [False, True])
def test_status_marks_stay_independent_of_home_decisions(tmp_path, monkeypatch, status):
    async def check(h, desk, dispatch, classify, publish):
        route = await input_row(h, "m0")
        home_id = json.loads(route["route_json"])["home_thread_id"]
        hinted = {"m0": {"tags": ["thread:" + home_id, "idea"], "home_decision": START,
                         "status_by_thread": {home_id: "query"}}}
        # The Home thread is never an ordinary status scope, so a hint is refused in either mode.
        assert error(await desk("assistant.classify", dispatch_id=dispatch, request_id="classify:" + dispatch,
                                inputs=hinted)) == "assistant_classify_tags_invalid"
        assert error(await classify(None)) == "home_decision_required"
        committed = await classify(START)
        assert committed["status"] == "committed" and "status_by_thread" not in committed["pass"]["classification"]["m0"]
        assert error(await publish()) == "home_discussion_ack_required"
        assert (await publish(True))["event_id"]
    home(tmp_path, monkeypatch, check, status=status)


def test_no_second_terminal_answer_for_a_completed_start(tmp_path, monkeypatch):
    from test_thread_direct import native_event

    async def check(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        second = (await input_row(h, "m1"))["dispatch_id"]
        assert (await classify(START, FIX))["status"] == "committed"
        assert (await publish(True, reply_to_message_ids=["m0", "m1"]))["event_id"]
        opened = await desk("assistant.open-discussion", dispatch_id=dispatch, expected_revision=1)
        await native_event(h, opened["chat"]["stream_id"], "Consider blue.", "assistant", "opening-answer")
        await h.filing.tick()
        [item] = (await pending(desk, dispatch))["home_handoffs"]
        first = await publish(message=item["final_message"])
        assert first["event_id"] and (await saved(h))[0]["completed_at"], first

        def report(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_terminal_reports VALUES
                    ('done',?,'lane-fixture',?,?,?,'digest','2026-12-23T08:00:00Z')""",
                             (COMPOSITE_CHAT, dispatch, SEAT_A, h.gen[SEAT_A]))
        await h.store.submit(report)
        result = dict(request_id="result:" + dispatch, composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                      reply_to_message_id="m0", publish_kind="result", message="Done.", evidence_refs=["done"])
        covered = dict(request_id="publish:" + second, composite_stream_id=COMPOSITE_CHAT, dispatch_id=second,
                       reply_to_message_id="m1", reply_to_message_ids=["m1", "m0"], response_state="final",
                       publish_kind="prose", message="Finished both.", owes="none")
        # A correlated result for the completed Start is refused by the Home guard.
        refused = await desk("assistant.publish", **result)
        assert error(refused) == "home_discussion_completed" and "event_id" not in refused, refused
        # Another dispatch's final cannot cover it either: its dispatch already closed.
        refused = await desk("assistant.publish", **covered)
        assert error(refused) == "assistant_publish_reply_unverified" and "event_id" not in refused, refused
        # The exact same-key replay still returns the one credited final.
        assert (await publish(message=item["final_message"]))["event_id"] == first["event_id"]
        # The other member still closes on its own.
        assert (await desk("assistant.publish", **dict(covered, reply_to_message_ids=["m1"])))["event_id"]
        assert pane.created == 1
    home(tmp_path, monkeypatch, check, count=2)


def test_a_retired_start_is_not_offered_again_by_a_correction(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await classify(START))["status"] == "committed"
        assert (await rpc(h, "setting.set", name=SWITCH, value="off"))["value"] == "off"
        assert (await rpc(h, "setting.set", name=SWITCH, value="enforce"))["value"] == "enforce"
        assert (await saved(h))[0]["stopped"] == "disabled"
        # The historical Start stays retired. A correction away from it is still allowed.
        assert (await classify(FIX, revision=1))["status"] == "corrected"
        assert (await saved(h))[0]["stopped"] == "disabled"
        # Offering a fresh Start that could not get a duty is refused, and saves nothing.
        refused = await classify(START, revision=2)
        assert error(refused) == "home_discussion_retired", refused
        view = await pending(desk, dispatch)
        assert view["unfinished_pass"]["revision"] == 2, view
        assert view["unfinished_pass"]["classification"]["m0"]["home_decision"] == FIX
        assert "home_handoffs" not in view
        # The input finishes as the direct action it now is.
        assert (await publish())["event_id"]
        assert [(row["stopped"], row["completed_at"]) for row in await saved(h)] == [("disabled", None)]
    home(tmp_path, monkeypatch, check)


def test_a_tag_only_edit_keeps_a_retired_start(tmp_path, monkeypatch):
    async def check(h, desk, dispatch, classify, publish):
        assert (await classify(START))["status"] == "committed"
        tags = (await pending(desk, dispatch))["unfinished_pass"]["classification"]["m0"]["tags"]
        home_tag = next(t for t in tags if t.startswith("thread:"))
        assert (await rpc(h, "setting.set", name=SWITCH, value="off"))["value"] == "off"
        assert (await rpc(h, "setting.set", name=SWITCH, value="enforce"))["value"] == "enforce"
        kept = await desk("assistant.classify", dispatch_id=dispatch, request_id="classify:" + dispatch, correct=True,
                          inputs={"m0": {"tags": [home_tag, "idea", "issue"]}}, expected_revision=1)
        assert kept["pass"]["classification"]["m0"]["home_decision"] == START, kept
        # No backfill: the retired Start gets no duty and no handoff.
        assert [row["stopped"] for row in await saved(h)] == ["disabled"]
        assert "home_handoffs" not in await pending(desk, dispatch)
    home(tmp_path, monkeypatch, check)
