"""One finish. What still waits belongs to the desk from then on, and later answers reach it once."""
from datetime import datetime, timedelta, timezone
import json

import pytest

import thread_lifecycle as lifecycle
import thread_staffing as staffing
import thread_tags as tags
from sessions import VerbError
from test_assistant_owed import auth as desk_auth
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_home_idea_chat import home, planner, seeded_start
from test_thread_answer import ANSWER, answer as saved_answer, assigned, seat
from test_thread_archive import archive, desk, done, fields, show
from test_thread_assets import answer, ask, setup, status
from test_thread_close import review, schema_two
from test_thread_desk_finish_guards import add_promise, add_reply_duty
from test_thread_direct import prepare
from test_thread_evolution import decide
from test_thread_lead_moves import auth
from test_thread_promises import post, start
from test_thread_publish_tags import run
from test_thread_record import rpc
from test_thread_registry import OPERATOR, command, configure, opened
from test_thread_rolling import answered, live, reviewed, send, settle, show as show_thread, suggest, tap, update
from test_thread_status import input_source
from test_thread_status_enforcement import desk_input
from test_thread_task import waits
from test_work_lane_thread_authority import bind, mode as lane_mode
from test_work_lanes import Env
from thread_items import commands, items, shown
import thread_duties
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def duties(h, state="open"):
    rows = await h.store.read_feature(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_assistant_owed WHERE source_kind='thread' AND state=? ORDER BY source_id", (state,))])
    return [row["source_id"].split(":")[1] for row in rows]


async def delivered(h, notify):
    """Everything that is on its way arrives, and nothing arrives twice."""
    for _ in range(3):
        await notify.recover_once()
        await h.queue.drain_once(force=True)


@pytest.mark.parametrize("then", ["finished", "reopened"])
def test_a_later_verdict_and_answer_reach_the_desk_once(tmp_path, monkeypatch, then):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PENTACLE_REPORT_SCHEMA_2", "1")

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            h.composite.thread_ledger = h.ledger
            assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.ask.ok"
            await schema_two(h, identity, notify, assets)
            async with desk(h, tmp_path, monkeypatch) as d:
                item = await show(d.web, identity)
                assert await archive(d.web, item) == done(item, "closed")
                assert await duties(h) == ["question", "report"]
                if then == "reopened":
                    await decide(h, "reopen", identity, "again")
                    await command(h, "lead.set", identity, stream=SEAT_B)
                # The author has left. Its card, its revision and its open parts are what the operator still sees.
                assert (await status(notify))["handler"]["stream_id"] == SEAT_A
                stale = await review(assets, "section.accept", section_id="first", accepted=True, expected_revision=2)
                assert stale["type"] == "asset.error", stale
                assert (await review(assets, "section.accept", section_id="first", accepted=True))["type"].endswith(".ok")
                sent = await review(assets, "review.submit", submit_id="verdict", question_id="review")
                assert sent.get("outcome") == "accept", sent
                await answer(notify)
                await delivered(h, notify)
                assert h.inputs_at(SEAT_A) == 2 and not h.inputs_at(SENDER) and not h.inputs_at(SEAT_B)
                assert not await assets._call("submit_pending", submit_id="verdict")
                assert (await status(notify))["state"] == "consumed"
                await h.composite.owed.tick()
                assert await duties(h) == [] and len(await duties(h, "closed")) == 2
                assert (await show(d.web, identity))["state"] == ("open" if then == "reopened" else "finished")

    _run(tmp_path, journey, front_desk=True)


async def finish(h, identity, caller, key="finish", **extra):
    seen = await command(h, "show", identity)
    return await lifecycle.close(h.ledger, dict(thread_id=identity, request_id=key, expected_revision=seen["revision"],
                                                reason="The discussion is over", **extra), caller)


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["desk", "delete", "placed"])
async def test_one_finish_keeps_every_open_thing(tmp_path, monkeypatch, way):
    # The wire tests of the archive prove the operator. Here it is about what the finish keeps.
    monkeypatch.setattr("thread_start._operator", lambda ledger, auth: OPERATOR["operator_principal"])
    async with live(tmp_path, preview=False) as h:
        h.composite.thread_ledger = h.ledger
        await desk_input(h, "ruling", "Close what is done")
        source = await input_source(h, "choice", "Go ahead")
        await answered(h)
        # A point nobody filed, a message nobody saved, a question, a promise, and a message of the main chat with the lead.
        await update(h, "choice", [dict(kind="decision", choice="Go ahead", source=source)])
        await input_source(h, "unsaved", "One more thing")
        await answered(h)
        await add_reply_duty(h)
        h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "one", "dedup_key": "one", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Which?", "body": "Choose", "response_mode": "free_text"})
        await add_promise(h)
        await fence(h, """UPDATE v2_thread_review_jobs SET question_needed='Which color?',question_source='colors',
            feedback='tap' WHERE thread_id=?""")
        if way == "desk":
            result = await finish(h, h.thread, h.desk)
        elif way == "delete":
            item = await show_thread(h)
            result = await h.ledger.request("thread.archive.v1", fields(item), OPERATOR)
        else:
            seen = await command(h, "status", h.thread, caller=h.desk)
            result = await command(h, "place", h.thread, caller=h.desk, expected_revision=seen["revision"],
                                   filing_position=seen["filing_position"], places=[], review=dict(kind="finish", reason="Done"))
            assert result["outcome"] == "closed"
        assert "wait_code" not in result
        assert (await show_thread(h))["state"] == "finished"
        left = await items(h)
        # A placement takes the open question for the one the desk still had to ask.
        assert set(left) == {"file", "question", "pledge", "feedback"} | ({"ask"} if way != "placed" else set())
        assert json.loads(left["file"]["source_ids"]) == ["unsaved", "P2"], left["file"]
        assert left["question"]["due_at"] is None and left["file"]["due_at"]
        # The main chat has its message back, and the finished thread holds nothing.
        shown = await show_thread(h)
        assert not shown["held"] and [row["message_id"] for row in shown["returned"]] == ["reply"]
        for _ in range(2):  # Nothing of it is done, so nothing ends, and a second look adds nothing.
            await h.composite.owed.tick()
            assert (await items(h)).keys() == left.keys()


async def task(h):
    return await h.store.read_feature(lambda conn: staffing.open_task(conn, h.thread))


@pytest.mark.asyncio
@pytest.mark.parametrize("cause,code", [
    ("keep_open", "thread_kept_open"), ("tap", "thread_kept_open"),
    ("until", "thread_kept_open"), ("preview", "thread_show_first"),
    ("review", "thread_review_busy"), ("unsent", "thread_report_pending"), ("submitting", "thread_report_pending"),
    ("message", "thread_pending_reply"), ("change", "thread_replacement_pending")])
async def test_a_finish_waits_only_for_these_and_then_goes_on(tmp_path, monkeypatch, cause, code):
    async with live(tmp_path, preview=cause in ("preview", "tap")) as h:
        monkeypatch.setattr("thread_start._operator", lambda ledger, auth: OPERATOR["operator_principal"])
        facts = {"busy": cause == "review", "reports": [dict(
            thread_id=h.thread, stream_id=h.source[0], asset_id="plan", revision=1, title="Plan", kind=cause)]
            if cause in ("unsent", "submitting") else []}

        async def found(*_):
            return facts

        monkeypatch.setattr("thread_duties.review_facts", found)
        change = {}
        monkeypatch.setattr("thread_replace.pending", lambda conn, thread: change.get(thread))
        until = tags.timestamp(datetime.now(timezone.utc) + timedelta(hours=1))
        if cause == "keep_open":
            placed = await reviewed(h, h.desk, keep_open=True)
            until = placed["review"]["keep_open_until"]
            assert until
        elif cause == "tap":
            assert (await send(h, tap(await suggest(h), "keep_open")))["outcome"] == "held"
        elif cause == "until":
            await reviewed(h, h.desk, keep_open_until=until)
        elif cause == "preview":
            await reviewed(h, h.desk, show_first_message_id="preview")
        elif cause == "change":
            change[h.thread] = {"state": "confirming", "deadline": until}
        elif cause == "message":
            await fence(h, "INSERT INTO v2_chat_send_fences(request_id,thread_id) VALUES ('moving',?)")
        before = await show_thread(h)
        waits = await finish(h, h.thread, h.desk)
        assert waits["wait_code"] == code and "duties" not in waits
        if cause in ("tap", "preview"):
            assert waits["retry_at"] is None  # Only the operator ends it.
        else:
            assert waits["retry_at"] == until if cause in ("keep_open", "until") else waits["retry_at"] < until
        assert (await show_thread(h))["revision"] == before["revision"] and not await items(h)
        opened = await task(h)
        assert opened["task_id"] == waits["task_id"]
        monkeypatch.setattr("thread_subscription._desk_recipient", lambda conn, composite: (
            h.desk["stream_id"], h.desk["session_generation"]))
        listed = await command(h, "due", caller=h.desk)
        mine, = [item for item in listed["tasks"] if item["thread_id"] == h.thread]
        assert mine["task_id"] == waits["task_id"] and mine["text"] in listed["text"]
        # A second try is the same task, and it says in plain words what it waits for.
        again = await command(h, "finish", h.thread, caller=h.desk, reason="The discussion is over")
        assert again["task_id"] == opened["task_id"]
        assert again["text"] == lifecycle.wait_words(code, again["retry_at"]) and "thread_" not in again["text"]
        assert lifecycle.WAITS[code] in again["text"] and (again["retry_at"] or "every few minutes") in again["text"]
        if cause in ("keep_open", "tap", "until", "preview"):
            # The operator's own Delete is newer than the hold.
            result = await h.ledger.request("thread.archive.v1", fields(before), OPERATOR)
            assert result["state"] == "finished"
        else:
            with pytest.raises(ValueError, match=code):
                await h.ledger.request("thread.archive.v1", fields(before), OPERATOR)
            facts.update(busy=False, reports=[])
            change.clear()
            await fence(h, "DELETE FROM v2_chat_send_fences WHERE thread_id=?")
            intent = json.loads((await task(h))["finish_intent"])
            result = await lifecycle.repeat(h.ledger, intent)
            assert result["state"] == "finished"
            # The app asks once more with its first request and gets the first result.
            assert (await h.ledger.request("thread.archive.v1", fields(before), OPERATOR))["state"] == "finished"
        assert (await task(h)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["hold", "until", "tap"])
async def test_a_later_word_to_keep_the_thread_ends_the_finish_that_waits(tmp_path, monkeypatch, word):
    monkeypatch.setattr("thread_start._operator", lambda ledger, auth: OPERATOR["operator_principal"])
    async with live(tmp_path, preview=word == "tap") as h:
        card = await suggest(h) if word == "tap" else None
        reasons = waits(monkeypatch)
        before = fields(await show_thread(h))
        with pytest.raises(ValueError, match="thread_report_pending"):
            await h.ledger.request("thread.archive.v1", before, OPERATOR)
        intent = json.loads((await task(h))["finish_intent"])
        # A review that keeps nothing open changes nothing.
        await reviewed(h, h.desk) if word != "tap" else None
        assert json.loads((await task(h))["finish_intent"]) == intent
        if word == "tap":
            assert (await send(h, tap(card, "keep_open")))["outcome"] == "held"
        else:
            held = await reviewed(h, h.desk, **({"keep_open": True} if word == "hold" else {"keep_open_until": "2099-01-01T00:00:00Z"}))
            assert held["finish_withdrawn"] and "The finish that was waiting is withdrawn" in held["text"]
        reasons.clear()
        assert await task(h) is None
        # The regular check had read the finish just before that word.
        assert await lifecycle.repeat(h.ledger, intent) is None
        assert (await show_thread(h))["state"] == "open"
        # A repeat of that Delete is still the earlier word. The apps give a new Delete an ID of its own.
        with pytest.raises(ValueError, match="thread_kept_open"):
            await h.ledger.request("thread.archive.v1", before, OPERATOR)
        again = dict(fields(await show_thread(h)), request_id="again")
        assert (await h.ledger.request("thread.archive.v1", again, OPERATOR))["state"] == "finished"


async def fence(h, sql):
    def write(conn):
        with conn:
            conn.execute(sql, (h.thread,))
    await h.store.submit(write)


@pytest.mark.asyncio
async def test_a_thread_that_changed_is_never_finished_by_the_repeat(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await reviewed(h, h.desk, keep_open=True)
        await finish(h, h.thread, h.desk)
        intent = json.loads((await task(h))["finish_intent"])
        await reviewed(h, h.desk, keep_open=False)
        await input_source(h, "later", "Wait, one more question")
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await lifecycle.repeat(h.ledger, intent)
        assert (await show_thread(h))["state"] == "open"


def question(h, key):
    h.db.create_agent_question(origin_thread_id=h.thread, envelope={
        "question_id": key, "dedup_key": key, "producer_stream_id": h.source[0],
        "producer_session_generation": h.source[1], "title": "Which?", "body": "Choose", "response_mode": "free_text"})


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["operator", "desk"])
@pytest.mark.parametrize("then", ["answer", "answer and question", "question", "message", "reopened"])
async def test_only_an_answer_leaves_a_delete_that_waits_in_force(tmp_path, monkeypatch, by, then):
    from test_thread_filing import set_stored_answer

    monkeypatch.setattr("thread_start._operator", lambda ledger, auth: OPERATOR["operator_principal"])
    async with live(tmp_path, preview=False) as h:
        question(h, "first")
        await h.ledger.filing.tick()
        reasons, before = waits(monkeypatch), fields(await show_thread(h))
        if by == "operator":
            with pytest.raises(ValueError, match="thread_report_pending"):
                await h.ledger.request("thread.archive.v1", before, OPERATOR)
        else:
            await finish(h, h.thread, h.desk)
        intent = json.loads((await task(h))["finish_intent"])
        if then.startswith("answer"):
            set_stored_answer(h.db, "first", {"text": "The blue one"})
            await h.ledger.filing.tick()
            assert (await show_thread(h))["revision"] != before["expected_revision"]
        if then.endswith("question"):
            question(h, "second")
        elif then == "message":
            await input_source(h, "later", "Wait, one more question")
        elif then == "reopened":
            await h.ledger.store.submit(lambda conn: reopened(conn, h))
        if then == "answer" and by == "operator":
            # It still waits, also for the app that asks again, and the desk cannot push it out.
            await lifecycle.repeat(h.ledger, intent)
            with pytest.raises(ValueError, match="thread_report_pending"):
                await h.ledger.request("thread.archive.v1", before, OPERATOR)
            with pytest.raises(ValueError, match="thread_operator_finish_waiting"):
                await finish(h, h.thread, h.desk)
            intent = json.loads((await task(h))["finish_intent"])
            reasons.clear()
            assert (await lifecycle.repeat(h.ledger, intent))["state"] == "finished"
            assert (await h.ledger.request("thread.archive.v1", before, OPERATOR))["state"] == "finished"
            return
        reasons.clear()
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await lifecycle.repeat(h.ledger, intent)
        assert (await show_thread(h))["state"] == "open"


def reopened(conn, h):
    """What a reopening writes of its own: an event, and the word that the thread goes on."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        lifecycle._write(conn, h.thread, "reopened", {"action": "thread.reopen", "reason": "Go on"}, "operator:fixture", None)
        lifecycle.goes_on(conn, "reopened", "operator:fixture", [h.thread], h.ledger.questions_path)


@pytest.mark.asyncio
async def test_a_finish_is_written_once_and_never_changed(tmp_path):
    async with live(tmp_path, preview=False) as h:
        seen = await show_thread(h)
        intent = dict(thread_id=h.thread, request_id="once", expected_revision=seen["revision"], reason="Done")
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await lifecycle.close(h.ledger, dict(intent, expected_revision="old"), h.desk)
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await lifecycle.close(h.ledger, dict(intent, expected_lead={"stream_id": "node-a:other", "generation": "g"}), h.desk)
        first = await lifecycle.close(h.ledger, intent, h.desk)
        again = await lifecycle.close(h.ledger, intent, h.desk)
        assert first["state"] == again["state"] == "finished" and first["revision"] == again["revision"]
        with pytest.raises(ValueError, match="thread_request_conflict"):
            await lifecycle.close(h.ledger, dict(intent, reason="Another reason"), h.desk)
        for caller in (auth(h.source), auth(("node-a:nobody", "g"))):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await lifecycle.close(h.ledger, dict(intent, request_id="other"), caller)
        await settle()
        assert len(h.phones.sent) == 1


@pytest.mark.asyncio
async def test_an_approval_that_waited_closes_nothing_once_the_operator_wrote_again(tmp_path, monkeypatch):
    async with live(tmp_path) as h:
        card, reasons = await suggest(h), waits(monkeypatch)
        with pytest.raises(ValueError, match="thread_report_pending"):
            await send(h, tap(card))
        intent = json.loads((await task(h))["finish_intent"])
        await input_source(h, "more", "Wait, one more question")
        reasons.clear()
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await lifecycle.repeat(h.ledger, intent)
        for key in ("tap", "again"):
            with pytest.raises(ValueError):
                await send(h, tap(card, key=key))
        assert (await command(h, "show", h.thread))["state"] == "open"


@pytest.mark.asyncio
async def test_an_approved_preview_finishes_with_what_is_still_open(tmp_path):
    async with live(tmp_path) as h:
        await add_reply_duty(h)
        await add_promise(h)
        card = await suggest(h)
        assert (await send(h, tap(card)))["outcome"] == "closed"
        assert (await send(h, tap(card)))["outcome"] == "closed"
        assert (await show_thread(h))["state"] == "finished" and set(await items(h)) == {"pledge"}


@pytest.mark.parametrize("then", ["done", "bound"])
def test_a_lane_goes_on_with_its_executor_and_the_desk(tmp_path, then):
    async def body(h):
        env = Env(h.store, h.composite, h.generation)
        await configure(h)
        identity = (await command(h, "open", title="Release work", caller=desk_auth(h)))["thread_id"]
        await lane_mode(h, "on")
        lane = (await env.adopt("stream:release", state="paused", lead=False, accountable_thread_id=identity))["lane"]
        result = await finish(h, identity, desk_auth(h))
        assert result["state"] == "finished" and set(await items(h)) == {"lane"}
        now = (await h.store.get_work_lane(lane["lane_id"]))["lane"]
        assert now["work_state"] == "paused" and "accountable_thread_id" not in now
        await lane_mode(h, "on")  # The count of lanes without a thread accepts the desk.
        updated = await env.op("set_state", {"to": "blocked", "blocker": "Waits", "reason": "Waits", "next_action": "Look again"},
                               lane=lane["lane_id"], version=now["version"], request_id="go-on")
        h.composite.thread_ledger = h.ledger
        await h.composite.owed.tick()
        listed = (await shown(h, desk_auth(h)))["lane"]
        _, finish_it, move_it = commands(listed["command"])
        assert (finish_it.lane_id, finish_it.to, finish_it.expected_version) == (lane["lane_id"], "done", updated["lane"]["version"])
        assert (move_it.lane_id, move_it.expected_version) == (lane["lane_id"], updated["lane"]["version"])
        if then == "done":
            await env.op("set_state", {"to": "done", "outcome": "Shipped", "reason": "Shipped"}, lane=finish_it.lane_id,
                         version=finish_it.expected_version, request_id="done")
        else:
            await bind(env, updated["lane"], await opened(h, "Next thread"))
        await h.composite.owed.tick()
        assert not await items(h)
    run(tmp_path, body)


def test_the_desk_settles_a_promise_of_a_finished_thread(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", "1")
    monkeypatch.setattr("thread_promises.ready", lambda conn, stream, store: True)

    async def body(h):
        await start(h)
        kept = await post(h, "plan", owes="Send link", owes_due="+1h")
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await finish(h, h.thread, desk_auth(h))
        await finish(h, h.thread, OPERATOR)
        rows = (await h.composite.owed.request("list", {}, desk_auth(h)))["items"]
        row, = [r for r in rows if r["owed_id"] == kept["owed_id"]]
        assert len(rows) == 2 and "review" in await items(h)
        assert row["owed_id"] == kept["owed_id"] and row["due_at"] == kept["next_check_in"]
        shown = await h.composite.owed.request("show", {"owed_id": kept["owed_id"]}, desk_auth(h))
        assert shown["source_text"]
    run(tmp_path, body)


def test_a_held_message_keeps_its_hold(tmp_path, monkeypatch):
    """A provider refused the agent. The finish hands the message to the desk and frees nothing."""
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, item, sequence = await assigned(h)
        h.composite.thread_ledger = ledger
        identity = item["thread_id"]

        def stop(conn):
            with conn:
                conn.execute("""UPDATE v2_assistant_composite_routes SET error_code='thread_work_security_refused'
                    WHERE dispatch_id=?""", (item["dispatch_id"],))

        await ledger.write(stop)
        result = await finish(h, identity, seat(h, SEAT_A))
        assert result["state"] == "finished"
        left = await items(h)
        assert set(left) == {"request"} and left["request"]["label"].startswith("Decide on the message held after a refusal")
        offered = (await shown(h, seat(h, SEAT_A)))["request"]["command"]
        assert "--result clean|refused" in offered
        for result in ("clean", "refused"):
            _, rule = commands(offered.replace("clean|refused", result))
            assert (rule.agent_stop_command, rule.result) == ("rule", result)
        for _ in range(2):
            await return_due(h.composite)
            await h.composite.owed.tick()
        kept = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT error_code,answered_by_event_id FROM v2_assistant_composite_routes WHERE dispatch_id=?",
            (item["dispatch_id"],)).fetchone())
        assert tuple(kept) == ("thread_work_security_refused", None)
        assert set(await items(h)) == {"request"} and not h.tmux.inputs
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, ANSWER, seat(h), request_id="final", **saved_answer(item, sequence))

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("by_desk", [True, False], ids=[pytest.HIDDEN_PARAM, "operator"])
def test_the_desk_answers_an_idea_whose_planner_never_did(tmp_path, monkeypatch, by_desk):
    async def check(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        identity = (await open_one("one"))["thread_id"]
        refusal = await publish(message="My own answer")
        assert refusal["error_code"] == "home_discussion_answer_required"
        result = await finish(h, identity, seat(h, SEAT_A) if by_desk else OPERATOR)
        assert result["state"] == "finished" and set(await items(h)) == {"home", "file"}
        look, = commands((await shown(h, seat(h, SEAT_A)))["home"]["command"])
        assert (look.dispatch_id, look.composite_stream_id) == (dispatch, h.composite.config.stream_id)
        assert (await publish(message="My own answer"))["event_id"]
        await h.composite.owed.tick()
        assert set(await items(h)) == {"file"}

    home(tmp_path, monkeypatch, check)


def test_a_message_on_its_way_is_waited_for_and_then_the_desk_has_it(tmp_path, monkeypatch):
    """The send got no proof. For half a minute it may still arrive, after that nobody waits for it."""
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = (await command(h, "open", title="Send", caller=seat(h, SEAT_A)))["thread_id"]
        await command(h, "lead.set", identity, stream=SEAT_B)
        found = [(identity, SEAT_B, "lost", [{"created_at": tags.timestamp()}])]
        monkeypatch.setattr("thread_native.unfiled_sends", lambda conn: iter(found))
        waits = await finish(h, identity, seat(h, SEAT_A))
        assert waits["wait_code"] == "thread_pending_reply"
        found[0][3][0]["created_at"] = "2026-01-01T00:00:00Z"
        result = await finish(h, identity, seat(h, SEAT_A))
        assert result["state"] == "finished"
        left = await items(h)
        row, = (await h.composite.owed.request("list", {}, seat(h, SEAT_A)))["items"]
        assert row["command"] == f"agent-orch thread-ledger thread answer {identity} lost --stream {SEAT_B} --message TEXT"
        assert set(left) == {"message"} and json.loads(left["message"]["source_id"].split(":", 2)[2]) == [SEAT_B, "lost"]

    _run(tmp_path, journey, front_desk=True)


def test_without_an_assistant_the_thread_stays_until_it_is_settled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.ask.ok"
            monkeypatch.setattr(type(h.composite), "enabled", False)
            before = await command(h, "show", identity)
            with pytest.raises(ValueError, match="thread_question_pending"):
                await finish(h, identity, OPERATOR)
            assert await command(h, "show", identity) == before and not await items(h)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_what_was_not_saved_ends_when_it_is(tmp_path):
    async with live(tmp_path, preview=False) as h:
        h.composite.thread_ledger = h.ledger
        source = await input_source(h, "unsaved", "One more thing")
        await answered(h)
        await finish(h, h.thread, h.desk)
        assert set(await items(h)) == {"file"}
        await decide(h, "reopen", h.thread, "again")
        await command(h, "lead.set", h.thread, stream=h.source[0])
        assert set(await items(h)) == {"file"}  # A return does not take it back.
        await update(h, "late", [dict(kind="mark", classification="query", source=source)])
        await h.composite.owed.tick()
        assert not await items(h)


@pytest.mark.asyncio
async def test_a_second_finish_adds_what_is_unsaved_since(tmp_path):
    async with live(tmp_path, preview=False) as h:
        h.composite.thread_ledger = h.ledger
        first = await input_source(h, "original", "Save my choice")
        await answered(h)
        await finish(h, h.thread, h.desk)
        looked_at = (await items(h))["file"]
        await decide(h, "reopen", h.thread, "again")
        await command(h, "lead.set", h.thread, stream=h.source[0])
        second = await input_source(h, "later", "And the second choice")
        await answered(h)
        await finish(h, h.thread, h.desk, key="finish-2")
        now = (await items(h))["file"]
        assert now["owed_id"] == looked_at["owed_id"] and sorted(json.loads(now["source_ids"])) == ["later", "original"]
        assert "2 messages" in now["label"]

        def late(conn):  # The check had read the entry before the second finish.
            with conn:
                thread_duties.settle(conn, looked_at, "file")
        await h.ledger.write(late)
        for left, source in ((["file"], first), ([], second)):
            await update(h, source["subject_id"], [dict(kind="mark", classification="query", source=source)], caller=h.desk)
            await h.composite.owed.tick()
            assert list(await items(h)) == left


@pytest.mark.asyncio
async def test_the_desk_settles_each_entry_with_the_command_it_names(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        h.composite.thread_ledger = h.ledger
        await input_source(h, "unsaved", "One more thing")
        await answered(h)
        await fence(h, """UPDATE v2_thread_review_jobs SET question_needed='Which color?',question_source='colors',
            feedback='tap' WHERE thread_id=?""")
        await finish(h, h.thread, h.desk)
        listed = await shown(h, h.desk)
        assert set(listed) == {"file", "ask", "feedback"}
        assert listed["file"]["source_ids"] == ["unsaved"] and "Which color?" in listed["ask"]["label"]
        read, save = commands(listed["file"]["command"])
        assert read.thread_id == save.thread_id == h.thread and save.key
        pending = (await command(h, "status", read.thread_id, caller=h.desk))["pending"]
        assert [item["source"]["subject_id"] for item in pending] == ["unsaved"]
        source = {key: value for key, value in pending[0]["source"].items() if key != "happened_at"}
        await update(h, save.key, [dict(kind="mark", classification="query", source=source)], caller=h.desk)
        await h.composite.owed.tick()
        assert set(await items(h)) == {"ask", "feedback"}
        for kind in ("ask", "feedback"):
            close, = commands(listed[kind]["command"])
            assert close.owed_id == listed[kind]["owed_id"]
            await h.composite.owed.request("close", dict(owed_id=close.owed_id, void=close.void, reason=close.reason), h.desk)
        assert not await items(h)
        assert not (await command(h, "status", h.thread, caller=h.desk))["pending"]


def test_the_desk_answers_a_saved_message_with_the_command_it_reads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        h.composite.thread_ledger, item, _ = await assigned(h)
        await finish(h, item["thread_id"], seat(h, SEAT_A))
        listed = (await shown(h, seat(h, SEAT_A)))["request"]
        look, reply = commands(listed["command"].replace("NUMBER", "1"))
        group, = (await rpc(h, "thread.pending-replies", seat(h, SEAT_A), thread_id=look.thread_id))["reply_sets"]
        assert group["members"] == listed["source_ids"] == [reply.original_request_id]
        done = await rpc(h, ANSWER, seat(h, SEAT_A), request_id="answer", thread_id=reply.thread_id, state="final", message=reply.message,
                         original_request_id=reply.original_request_id, dispatch_id=reply.dispatch_id,
                         assignment_sequence=group["assignment_sequence"])
        assert done["state"] == "answered"
        await h.composite.owed.tick()
        assert not await items(h)

    _run(tmp_path, journey, front_desk=True)


def test_the_desk_settles_the_comments_and_then_waits_for_the_verdict(tmp_path, monkeypatch):
    from test_thread_report_feedback import call, partial, start as report

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            h.composite.thread_ledger = h.ledger
            await report(h, identity, notify, assets, monkeypatch)
            await partial(assets)
            await delivered(h, notify)
            assert (await finish(h, identity, seat(h, SEAT_A)))["state"] == "finished"
            listed = (await shown(h, seat(h, SEAT_A)))["report"]
            assert listed["source_ids"] == ["note"] and listed["due_at"]
            look, resolve = commands(listed["command"])
            assert look.asset_command == "review" and resolve.asset_extra_args == ["findings", "note"]
            done = await call(assets, "comment.resolve", seat(h, SEAT_A), comment_id=resolve.asset_extra_args[1],
                              expected_revision=resolve.expected_revision, note=resolve.note)
            assert done["type"] == "asset.comment.resolve.ok", done
            await h.composite.owed.tick()
            waits = (await shown(h, seat(h, SEAT_A)))["report"]
            assert waits["owed_id"] == listed["owed_id"] and waits["due_at"] is None and not waits["source_ids"]
            look, = commands(waits["command"])
            assert look.asset_command == "get" and look.session == SENDER

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("opening", ["new", "existing", "mismatched"])
def test_desk_discussion_uses_its_original_input_and_can_finish(tmp_path, monkeypatch, opening):
    import thread_public_append

    async def check(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        with monkeypatch.context() as old:
            if opening != "new":
                # A previous release opened the Chat without writing its origin.
                old.setattr(thread_public_append, "record_public_open", lambda *args: None)
            opened = await open_one("one")
        identity = opened["thread_id"]
        binding = opened["chat"]
        lead = auth((binding["stream_id"], binding["generation"]))
        if opening == "mismatched":
            def mismatch(conn):
                with conn:
                    conn.execute("UPDATE v2_home_discussions SET target_generation='other' WHERE thread_id=?", (identity,))
            await h.store.submit(mismatch)
        if opening != "new":
            await h.ledger.initialize()
            await h.ledger.initialize()
        key = await h.store.read_feature(lambda c: c.execute(
            "SELECT send_key FROM v2_home_discussions WHERE thread_id=?", (identity,)).fetchone()[0])
        source = dict(subject_kind="direct_message", subject_stream=binding["stream_id"], subject_id=key)

        async def save(caller, reference=source):
            return await command(h, "update", identity, caller=caller, key="initial",
                                 changes=[dict(kind="objective", text="Decide the colors", source=reference)])

        for other in (seat(h, SEAT_A), seat(h, SEAT_B), {**lead, "session_generation": "stale"}):
            with pytest.raises(ValueError, match="unauthorized"):
                await save(other)
        if opening == "mismatched":
            with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
                await save(lead)
            return
        with pytest.raises(ValueError, match="thread_status_source_unavailable"):
            await save(lead, {**source, "subject_id": "home-input-other"})
        assert (await save(lead))["changed"] == 1
        state = await command(h, "status", identity, caller=lead)
        assert state["current"]["objective"]["source"]["subject_id"] == key
        result = await command(h, "finish", identity, caller=seat(h, SEAT_A), reason="Discussion complete")
        assert result["state"] == "finished" and set(await items(h)) == {"home"}

    home(tmp_path, monkeypatch, check, status=True)
