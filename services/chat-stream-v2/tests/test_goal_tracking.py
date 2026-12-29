"""Goal reminders through the source census, real prompt CLI and durable outbox."""
from datetime import datetime, timezone
import hashlib
import time

import pytest

from _shared.work_goals import goal_id
from work_goal_tracking import QUESTION_PREFIX
from test_question_contract_d3 import _ask
from test_work_item_tracking import dispatch, instance, isolated_config, notices
from test_work_lane_alert_sink import adopt, drain
from test_work_lane_goals import reconcile, scanner, write_goal, write_item
from test_work_lane_progress_socket import cli_call
from test_work_lanes import synthetic_epic
from store import STREAM_TOKEN_HASH_VERSION

FD = "fixture:v2-test"
GOAL = "epic_fixture"
OTHER = "epic_other"
HOUR = 3600


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


async def fixture_lane(env, root):
    lane = await adopt(env)
    key = lane["lane_id"]
    write_goal(root, key, name=synthetic_epic("stream:synthetic-lane").removeprefix("epic_"))
    write_goal(root, key, rank=1000)
    write_item(root, "first", status="deprecated")
    write_item(root, "second", status="deprecated")
    return lane


def wire_questions(env):
    env.notify._assistant_binding = env.composite.binding
    env.inventory.open_goal_questions = env.notify.open_goal_questions
    env.queue.comms.goal_tracking_input = env.notify.goal_tracking_input


async def pending_notices(env):
    return [row for row in await notices(env)
            if row["meta"].get("goal_tracking") and not row["delivered_at"] and not row["terminal_at"]]


async def snapshot(env, root):
    await reconcile(env.store, scanner(root))
    await drain(env)


@pytest.fixture
def clock(monkeypatch, isolated_config):
    now = [int(time.time())]
    monkeypatch.setenv("PENTACLE_ITEM_TRACKING_RELEASE", "1")
    monkeypatch.setattr("store_work_lanes._now", lambda: stamp(now[0]))
    monkeypatch.setattr("store_routing._routing_iso_now", lambda: stamp(now[0]))
    return now


@pytest.mark.asyncio
async def test_new_installation_warns_once_for_deprecated_goal(tmp_path, monkeypatch, isolated_config):
    monkeypatch.delenv("PENTACLE_ITEM_TRACKING_RELEASE")
    monkeypatch.delenv("PENTACLE_GOAL_TRACKING_RELEASE", raising=False)
    async with instance(tmp_path) as env:
        wire_questions(env)
        await fixture_lane(env, tmp_path)
        await snapshot(env, tmp_path)
        notice, = await pending_notices(env)
        assert notice["meta"]["epic_id"] == GOAL
        assert notice["meta"]["deprecated_count"] == 2
        assert await dispatch(env) == 1
        await drain(env)
        assert await pending_notices(env) == []


@pytest.mark.asyncio
async def test_full_paused_lane_census_only_repeats_qualifying_goals(tmp_path, clock):
    async with instance(tmp_path) as env:
        wire_questions(env)
        lane = await fixture_lane(env, tmp_path)
        lane_id = lane["lane_id"]
        for i in range(9):
            name = f"other_{i}"
            write_goal(tmp_path, lane_id, name=name, rank=i)
            write_item(tmp_path, name, epic=f"epic_{name}")
        write_goal(tmp_path, lane_id, name="other", rank=999)
        write_item(tmp_path, "other", epic=OTHER, status="deprecated")
        write_goal(tmp_path, lane_id, name="mixed")
        write_item(tmp_path, "live", epic="epic_mixed")
        write_item(tmp_path, "retired", epic="epic_mixed", status="deprecated")
        write_goal(tmp_path, lane_id, name="completed")
        write_item(tmp_path, "done", epic="epic_completed", status="completed")
        write_item(tmp_path, "was_dropped", epic="epic_completed", status="deprecated")
        charter = write_goal(tmp_path, lane_id, name="parked")
        charter.write_text(charter.read_text().replace('\n---\n', '\nparked_at: "2026-12-01"\nparked_reason: Later\n---\n', 1))
        write_item(tmp_path, "parked", epic="epic_parked", status="deprecated")
        write_goal(tmp_path, lane_id, name="partial")
        write_item(tmp_path, "partial_existing", epic="epic_partial", status="deprecated")
        partial = write_item(tmp_path, "partial_new", epic="epic_partial", status="backlog")
        (partial / "spec.md").unlink()
        await snapshot(env, tmp_path)

        lane_frame = (await env.inventory.current())["lanes"][0]
        assert lane_frame["state"] == "paused"
        assert goal_id(GOAL) not in {goal["goal_id"] for goal in lane_frame["goals"]}
        first = {row["meta"]["epic_id"]: row for row in await pending_notices(env)}
        assert first.keys() == {GOAL, OTHER}
        assert first[GOAL]["meta"]["deprecated_count"] == 2
        assert "2 deprecated" in first[GOAL]["body"]
        assert await dispatch(env) == 2
        await drain(env)
        assert await pending_notices(env) == []
        clock[0] += HOUR - 1
        await drain(env)
        assert await pending_notices(env) == []
        clock[0] += 3 * HOUR
        await drain(env)
        repeated = {row["meta"]["epic_id"]: row for row in await pending_notices(env)}
        assert repeated.keys() == first.keys()
        await drain(env)
        assert len(await pending_notices(env)) == 2
        assert all(repeated[epic]["meta"]["occurrence"] == first[epic]["meta"]["occurrence"] for epic in first)
        assert await dispatch(env) == 2


async def question_cli(env, root, key):
    env.server.port = 0
    env.server.blobs = None
    env.server.handlers.update(env.notify.wire_handlers())
    token_hash = hashlib.sha256(b"fixture-lane-token").hexdigest()
    assert await env.store.grant_stream_token("fixture", "v2-test", token_hash, STREAM_TOKEN_HASH_VERSION) == "ok"
    port = await env.server.bind()
    try:
        return await cli_call(port, root, "ask", "--question-id", "goal-question",
                              "--dedup-key", key, "--title", "What should happen to this goal?",
                              "--body", "Choose the disposition for the fixture goal.",
                              "--option", "Remove", "--option", "Replace", "--option", "Park",
                              "--ttl", "60", command="prompt", stream_id=FD)
    finally:
        await env.server.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["answered", "expired"])
async def test_late_durable_question_holds_pending_reminder_across_restart(tmp_path, clock, terminal):
    async with instance(tmp_path) as env:
        wire_questions(env)
        lane = await fixture_lane(env, tmp_path)
        write_goal(tmp_path, lane["lane_id"], name="other")
        write_item(tmp_path, "other", epic=OTHER, status="deprecated")
        await snapshot(env, tmp_path)
        first = {row["meta"]["epic_id"]: row for row in await pending_notices(env)}
        key = f"{QUESTION_PREFIX}{goal_id(GOAL)}:{first[GOAL]['meta']['occurrence']}"
        unbound = await env.server.sessions.open("fixture", "unbound", provider="codex", visibility="visible")
        forbidden = _ask("unbound-goal-question", producer="fixture:unbound")
        forbidden["envelope"]["dedup_key"] = key
        forbidden["_auth_context"]["session_generation"] = unbound["session_generation"]
        denied = await env.notify.prompt(forbidden)
        assert denied["error_code"] == "question_unauthorized"
        question = await question_cli(env, tmp_path, key)
        assert question["type"] == "prompt.ask.ok", question
        assert await env.notify.open_goal_questions() == {key}
        duplicate = _ask("duplicate-goal-question", producer=FD)
        duplicate["envelope"]["dedup_key"] = key
        duplicate["_auth_context"]["session_generation"] = env.origin["session_generation"]
        denied = await env.notify.prompt(duplicate)
        assert denied["error_code"] == "prompt_invalid"
        assert "already belongs to open question" in denied["message"]
        unrelated = _ask("unrelated-goal-question", producer=FD)
        unrelated["_auth_context"]["session_generation"] = env.origin["session_generation"]
        assert (await env.notify.prompt(unrelated))["type"] == "prompt.ask.ok"
        if terminal == "answered":
            snoozed = await env.notify.prompt({"type": "prompt.snooze", "question_id": "goal-question",
                "until": stamp(clock[0] + 4 * HOUR), "_auth_context": {"operator_authenticated": True}})
            assert snoozed["type"] == "prompt.snooze.ok", snoozed
        assert await dispatch(env) == 1
        assert first[OTHER]["notice_id"] in env.provider.pastes[0]
        assert first[GOAL]["notice_id"] not in env.provider.pastes[0]
        assert len(await pending_notices(env)) == 1

    async with instance(tmp_path, reuse_session=True) as env:
        wire_questions(env)
        assert await env.notify.open_goal_questions() == {key}
        for _ in range(2):
            clock[0] += HOUR
            await drain(env)
            assert await dispatch(env) == 1
        assert all(first[GOAL]["notice_id"] not in paste for paste in env.provider.pastes)
        waiting, = await pending_notices(env)
        assert waiting["notice_id"] == first[GOAL]["notice_id"]
        if terminal == "answered":
            option = question["question"]["envelope"]["options"][0]["value"]
            response = await env.notify.prompt({"type": "prompt.answer", "question_id": "goal-question",
                "selections": [option], "_auth_context": {"operator_authenticated": True}})
            assert response["type"] == "prompt.answer.ok", response
            await env.queue.drain_once(kinds=["notification_answer"], force=True)
            assert any("[notification.answer]" in paste for paste in env.provider.pastes)
        else:
            assert question["question"]["notification_id"] in await env.notify._db.call("expire_due", stamp(clock[0]))
        assert not await env.notify.open_goal_questions()
        clock[0] += HOUR
        await drain(env)
        assert await dispatch(env) == 2
        assert any(first[GOAL]["notice_id"] in paste for paste in env.provider.pastes)


@pytest.mark.asyncio
async def test_source_and_question_outages_keep_pending_occurrence_until_verified_change(tmp_path, clock, monkeypatch):
    async with instance(tmp_path) as env:
        wire_questions(env)
        await fixture_lane(env, tmp_path)
        await snapshot(env, tmp_path)
        opening, = await pending_notices(env)
        occurrence = opening["meta"]["occurrence"]
        goal = tmp_path / "epics" / "fixture.md"
        contents = goal.read_text()

        # A question-store failure defers the first possible paste.
        async def unavailable():
            raise OSError("question store unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(env.notify, "open_goal_questions", unavailable)
            assert await dispatch(env) == 0
        assert (await pending_notices(env))[0]["notice_id"] == opening["notice_id"]

        # An ambiguous source cannot acknowledge or deliver a retained occurrence.
        duplicate = tmp_path / "epics" / "ambiguous.md"
        duplicate.write_text(contents)
        await snapshot(env, tmp_path)
        assert await dispatch(env) == 0
        assert (await pending_notices(env))[0]["meta"]["occurrence"] == occurrence
        duplicate.unlink()

        # An added live member fences the pending input before the hourly pass.
        replacement = write_item(tmp_path, "replacement")
        await reconcile(env.store, scanner(tmp_path))
        assert await dispatch(env) == 0
        await drain(env)
        assert await pending_notices(env) == []
        assert not await env.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_goal_tracking WHERE epic_id=?", (GOAL,)).fetchone())

        replacement.rename(replacement.parent.parent / "deprecated" / replacement.name)
        clock[0] += HOUR
        await snapshot(env, tmp_path)
        reopened, = await pending_notices(env)
        assert reopened["meta"]["occurrence"] != occurrence
        assert reopened["meta"]["deprecated_count"] == 3
        assert env.provider.pastes == []


@pytest.mark.asyncio
async def test_goals_keep_notice_and_question_identity_on_front_desk_handoff(tmp_path, clock):
    async with instance(tmp_path) as env:
        wire_questions(env)
        lane = await fixture_lane(env, tmp_path)
        write_goal(tmp_path, lane["lane_id"], name="other")
        write_item(tmp_path, "other", epic=OTHER, status="deprecated")
        await snapshot(env, tmp_path)
        initial = {row["meta"]["epic_id"]: row for row in await pending_notices(env)}
        key = f"{QUESTION_PREFIX}{goal_id(GOAL)}:{initial[GOAL]['meta']['occurrence']}"
        await question_cli(env, tmp_path, key)

        target = "fixture:next-desk"
        row = await env.server.sessions.open("fixture", "next-desk", provider="codex", visibility="visible")
        generation = row["session_generation"]

        def rebind(conn):
            with conn:
                conn.execute("INSERT OR REPLACE INTO v2_assistant_direct_binding(name,stream_id,generation,revision,updated_at) "
                             "VALUES(?,?,?,1,?)", (env.composite.config.name, target, generation, stamp(clock[0])))

        await env.store.submit(rebind)
        await env.composite.load_binding()
        assert await env.notify.transfer_questions_for_handoff(
            {"stream_id": FD, "session_generation": env.origin["session_generation"]},
            {"stream_id": target, "session_generation": generation},
        ) == 1
        assert await env.notify.open_goal_questions() == {key}

        async def proof(text):
            await env.store.append_session_event(target, dict(stream_id=target, host="fixture",
                provider="codex", session_name="next-desk", session_id=generation, timestamp=stamp(clock[0]),
                kind="USER", text=text), identity="fixture-recipient:" + text, limit=500)

        env.provider.user = proof
        assert await dispatch(env) == 1
        rows = {row["meta"]["epic_id"]: row for row in await notices(env)}
        assert all(rows[epic]["notice_id"] == initial[epic]["notice_id"] for epic in initial)
        assert rows[OTHER]["recipient_stream_id"] == target and rows[OTHER]["delivered_at"]
        assert rows[GOAL]["delivered_at"] is None
        assert await dispatch(env) == 0
        assert len(env.provider.pastes) == 1
