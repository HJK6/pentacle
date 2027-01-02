"""A new work commission by the active desk needs an independently checked origin."""
import pytest

from sessions import VerbError
from start_threads import StartThreads
from test_start_threads import Desk, HOST, agent, change, seat
from test_thread_home_route import classify, desk_answer, journey_of, opened, say
from test_work_lane_assignment import env  # noqa: F401 - fixture

DENIED = "home_work_requires_thread"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["planner", "promptless", "bare_thread", "unknown", "reason", "started", "seat", "off"])
async def test_desk_commission_origin(env, case):
    desk = await Desk.open(env)
    thread = await desk.thread()
    msg = desk.start(thread_id=thread)
    if case in {"planner", "off"}:
        msg = desk.start(spec=None, role="planner", no_thread_reason="Check a report")
    if case == "off":
        await change(env.store, "INSERT OR REPLACE INTO kv(k,v) VALUES ('thread.home.route.mode','off')")
    elif case == "promptless":
        msg = desk.start(spec=None, role="worker", thread_id=thread)
        msg.pop("command")
    elif case == "bare_thread":
        msg = desk.start(spec=None, role="planner", thread_id=thread)
    elif case == "unknown":
        msg["home_message_id"] = "unverified"
    elif case == "reason":
        msg = desk.start(home_message_id="unverified", no_thread_reason="Routine work")
    elif case == "seat":
        other = await seat(env.store, "lead", desk.target, assigned=desk.target)
        msg = agent(other, role="planner")
    if case in {"seat", "started", "off"}:
        assert (await desk.ctl.spawn(msg, HOST))["type"] == "spawn.ok"
    else:
        with pytest.raises(VerbError) as refusal:
            await desk.ctl.spawn(msg, HOST)
        assert refusal.value.code == DENIED
        await desk.nothing_started()


@pytest.mark.usefixtures("virtual_submission_clock")
def test_desk_commission_origin_inline_and_wrong_thread(tmp_path, monkeypatch):
    async def body(h, client):
        starts = StartThreads(h.ledger)
        from test_thread_direct import install_transcript
        from test_thread_home_route import rpc, SEAT_B
        from home_handover import drain
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "inline")
        await classify(h, row, own, {"places": []})
        await desk_answer(h, row)
        row, own = await say(h, client, "ongoing")
        await classify(h, row, own, {"places": [h.thread]})
        msg = dict(_auth_context=h.desk, objective="Investigate the issue", role="planner",
                   home_message_id="ongoing", thread_id=h.thread)
        assert (await starts.refusal(msg)).code == DENIED
        await drain(h.ledger)
        assert await starts.refusal(msg) is None
        for wrong in (dict(home_message_id="inline"), dict(home_message_id=""),
                      dict(thread_id=await opened(h, "Another topic"))):
            refusal = await starts.refusal(msg | wrong)
            assert refusal and refusal.code == DENIED
        await rpc(h, "thread.finish", thread_id=h.thread)
        assert (await starts.refusal(msg)).code == DENIED
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["direct", "held", "scheduled"])
async def test_desk_commission_origin_checked_in_claim(env, path):
    """A held or scheduled link may stop being valid before the seat is claimed."""
    import home_handover

    desk = await Desk.open(env)
    origin = dict(thread_id=await desk.thread(), home_message_id="original")
    checked = []

    def changed(conn, stream, key, identity):
        assert (stream, key, identity) == (desk.ledger.composite_stream, "original", origin["thread_id"])
        checked.append(conn.in_transaction)
        if conn.in_transaction:
            raise ValueError(DENIED)

    env.monkeypatch.setattr(home_handover, "require_work", changed, raising=False)
    if path == "direct":
        with pytest.raises(VerbError) as error:
            await desk.spawn(**origin)
        assert error.value.code == DENIED
    elif path == "held":
        advisor = await seat(env.store, "advisor", role="advisor")
        msg = dict(desk.start(key="held", **origin), request_id="held", type="spawn")
        pending = await desk.server._on_spawn(msg)
        assert pending["type"] == "spawn.pending_ruling"
        ruled = await desk.server._on_assistant_ruling({
            "request_id": "approve", "ruling_request_id": pending["ruling_request_id"], "ruling": "approve",
            "_auth_context": agent(advisor)["_auth_context"]})
        assert ruled["state"] == "release_blocked"
    else:
        inserted = await desk.schedules.schedule_insert(desk.once(**origin))
        schedule_id = inserted["schedule"]["schedule_id"]
        with pytest.raises(VerbError) as error:
            await desk.schedules.schedule_reschedule(desk.call(
                "schedule.reschedule", schedule_id=schedule_id, fires_at_utc=desk.once()["fires_at_utc"],
                no_thread_reason="Changed plans"))
        assert error.value.code == DENIED
        with pytest.raises(VerbError) as error:
            await desk.schedules.schedule_run(desk.call("schedule.run", schedule_id=schedule_id))
        assert error.value.extra["schedule"]["last_error_code"] == DENIED
    assert checked and checked[-1] and not all(checked)
    assert desk.tmux.created == 0
    assert not await desk.store.reservations(include_expired=True)


@pytest.mark.asyncio
async def test_invalid_origin_precedes_advisor_ruling(env):
    desk = await Desk.open(env)
    await seat(env.store, "advisor", role="advisor")
    msg = dict(desk.start(key="held", thread_id=await desk.thread(), home_message_id="missing"),
               request_id="held", type="spawn")
    with pytest.raises(VerbError) as error:
        await desk.server._on_spawn(msg)
    assert error.value.code == DENIED
    await desk.nothing_started()


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("ended", ["finish", "park", "finish and undo a merge"])
def test_an_agent_starts_for_a_closed_thread_that_the_operator_wants_back(tmp_path, monkeypatch, ended):
    async def body(h, client):
        from test_one_way_threads import LANE, lanes
        from test_thread_direct import OPERATOR
        from test_thread_home_exchanges import merge
        from test_thread_home_route import rpc
        from test_thread_leads import seat as open_seat
        from test_thread_merge_work import split
        starts = StartThreads(h.ledger)
        await h.store.submit(lanes(LANE))
        await open_seat(h, "fixture:first")
        thread = (await rpc(h, "thread.open", h.desk, title="Balcony", lead="fixture:first", home_lane=LANE))["thread_id"]

        async def change(action, message, **fields):
            shown = await rpc(h, "thread.show", h.desk, thread_id=thread)
            return await rpc(h, "thread." + action, h.desk, thread_id=thread, request_id=action + message, reason="Asked for",
                             ruling_message_id=message, expected_revision=shown["revision"], **fields)

        async def start(message, **fields):
            """The code of the refusal, the same at the request and under the reservation lock."""
            msg = dict(_auth_context=h.desk, objective="Lead the balcony thread", role="planner", thread_id=thread, **fields)
            if message:
                msg["home_message_id"] = message
            refusal = await starts.refusal(msg)
            try:
                await h.store.submit(lambda conn: starts.check_claim(conn, msg, None))
                claimed = None
            except VerbError as error:
                claimed = error.code
            assert claimed == (refusal and refusal.code)
            return claimed

        await say(h, client, "close it")
        await change(ended.split()[0], "close it", **({"due_at": "2099-01-01T00:00:00Z"} if ended == "park" else {}))
        if "undo" in ended:
            other = h.thread
            await merge(h, thread, other)
            await say(h, client, "open the merged one")
            assert await start("open the merged one") == DENIED
            h.thread = thread
            await rpc(h, "thread.merge.undo", OPERATOR, **await split(h, other, "split", OPERATOR))
        await say(h, client, "open it again")
        with pytest.raises(VerbError, match=f"--thread {thread} --home-message-id='open it again'.*--lead"):
            await change("reopen", "open it again")
        assert await start("open it again") is None
        # Only a message that came after the closing can ask for the thread.
        for message in ("close it", "unknown", None):
            assert await start(message) == DENIED
        assert (await rpc(h, "thread.show", h.desk, thread_id=thread))["state"] != "open"
        await open_seat(h, "fixture:second")
        shown = await change("reopen", "open it again", lead="fixture:second")
        assert (shown["state"], shown["lead"]["stream_id"]) == ("open", "fixture:second")
        assert await start("open it again") == DENIED
    journey_of(tmp_path, monkeypatch, body)


KV = "INSERT INTO kv(k,v) VALUES ('assistant.%s','%s')"
RULING = ("INSERT INTO v2_assistant_lane_rulings(ruling_request_id,request_key,action,intent_digest,intent_json,requester_stream_id,"
          "requester_generation,authority_stream_id,authority_generation,target_stream_id,target_generation,created_at,deadline,state) "
          "VALUES ('earlier','earlier','session_close','x','{}','x','x','fixture:advisor','x','x','x',1,1,'done')")
CHOSEN = {"lost": KV % ("authority.stream_id", "fixture:advisor"), "taken back": KV % ("authority.stream_id", ""),
          "short sessions": KV % ("authority.session_kinds", '["spawn"]'), "saved shape": KV % ("authority.shape", "{}"),
          "guided once": KV % ("guidelines.advisor", "{}"), "ruled once": RULING,
          "seen lost": KV % ("authority.loss_notice", '{"epoch":2,"open":true,"state":"unconfigured"}')}


async def desk_command(h, tmp_path, *args, actor=None):
    import asyncio
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys
    from test_assistant_composite_addressing import SEAT_A
    from test_send_semantics import HOST as SERVICE_HOST
    actor = actor or SEAT_A
    services = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PENTACLE_", "AGENT_ORCH_"))}
    env.update(PYTHONPATH=os.pathsep.join(map(str, (services / "agent-orch", services))), AGENT_ORCH_HOST_ID=SERVICE_HOST,
               HOME=str(tmp_path),
               AGENT_ORCH_WS_URL=f"ws://127.0.0.1:{h.server.port}", AGENT_ORCH_STREAM_ID=actor,
               AGENT_ORCH_STREAM_TOKEN="fixture-" + actor, AGENT_ORCH_TOKEN="",
               AGENT_ORCH_RUNTIME_DIR=str(tmp_path / "cli"))
    done = await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "agent_orch.cli", *args],
                                   env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("action", ["advice", "send", "chosen", "previous", "legacy"])
def test_optional_advisor_over_socket(tmp_path, monkeypatch, action):
    from test_assistant_composite_addressing import SEAT_A, SEAT_B
    from test_assistant_home_protection import seat
    from test_thread_home_route import query

    async def body(h, client):
        rules = h.server.lane_rulings
        async with seat(h, SEAT_A):
            if action == "advice":
                question = tmp_path / "request"
                question.write_text("Double check the plan")
                result = await desk_command(h, tmp_path, "assistant", "advise", "--work-item", "none",
                                            "--body-file", str(question))
                assert result.get("error_code") == "assistant_authority_unconfigured", result
                assert "No advisor" in result["error"]
                assert not await query(h, "SELECT 1 FROM v2_assistant_lane_rulings")
                return

            target = "localhost:assigned"
            await h.sessions.open("localhost", "assigned", provider="claude", assigned_spec_id="spec_demo__linked")
            if action == "chosen":
                await h.store.put("assistant.authority.stream_id", SEAT_B)
            if action in ("previous", "legacy"):
                await h.store.put("assistant.authority.stream_id", "")
            result = await desk_command(h, tmp_path, "send", target, "571", "Check the plan")
            if action == "send":
                assert result.get("delivery") == "landed", result
                assert h.inputs_at(target) == 1
                assert not await query(h, "SELECT 1 FROM v2_assistant_lane_rulings")
                return

            assert result.get("reason") == "pending_ruling" and not h.inputs_at(target), result
            rid = result["ruling_request_id"]
            if action == "legacy":
                # Old unconfigured installs left these same blank-authority holds behind.
                await change(h.store, "DELETE FROM kv WHERE k='assistant.authority.stream_id'")
                await rules.tick()
                await rules.tick()
                held = await rules._fetch(rid)
                assert held["state"] == "release_blocked" and "new" in held["reason"], held
                assert not h.inputs_at(target)
                assert len(await query(h, "SELECT 1 FROM v2_outbound_notices WHERE notice_id=?",
                                       "assistant-lane-ruling-result:" + rid)) == 1
                retry = await desk_command(h, tmp_path, "send", target, "572", "Check the plan")
                assert retry.get("delivery") == "landed" and h.inputs_at(target) == 1
                return

            await rules.tick()
            assert (await rules._fetch(rid))["state"] == "pending"
            if action == "chosen":
                async with seat(h, SEAT_B):
                    result = await desk_command(h, tmp_path, "assistant", "ruling", "--ruling-request-id", rid,
                                                "--request-id", "release", "--ruling", "approve", actor=SEAT_B)
                    assert result.get("state") == "done" and h.inputs_at(target) == 1, result
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("previous", [False, True])
def test_empty_session_kinds_over_socket(tmp_path, monkeypatch, previous):
    from advisor_sessions import KINDS_KEY, SHAPE_KEY
    from test_assistant_composite_addressing import SEAT_A, SEAT_B
    from test_assistant_home_protection import seat

    async def body(h, client):
        async with seat(h, SEAT_A):
            authority = ("assistant", "authority", "--session-kinds")
            if previous:
                await h.store.put("assistant.authority.stream_id", SEAT_B)
                await h.store.put(SHAPE_KEY, '{"provider":"codex","model":"fixture","effort":"high","account":"fixture"}')
                enabled = await desk_command(h, tmp_path, *authority, "send")
                assert enabled["session_kinds"] == ["send"]
            cleared = await desk_command(h, tmp_path, *authority, "none")
            assert cleared["session_kinds"] == []
            target = "localhost:assigned"
            await h.sessions.open("localhost", "assigned", provider="claude", assigned_spec_id="spec_demo__linked")
            sent = await desk_command(h, tmp_path, "send", target, "571", "Check the plan")
            if previous:
                assert sent.get("reason") == "pending_ruling" and not h.inputs_at(target), sent
                assert await h.store.get(KINDS_KEY) == "[]"
                return

            question = tmp_path / "request"
            question.write_text("Double check the plan")
            advice = await desk_command(h, tmp_path, "assistant", "advise", "--work-item", "none",
                                        "--body-file", str(question))
            assert sent.get("delivery") == "landed" and h.inputs_at(target) == 1, (sent, advice)
            assert advice.get("error_code") == "assistant_authority_unconfigured", advice
            assert await h.store.get(KINDS_KEY) is None
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_without_an_advisor_only_a_reopening_starts_at_once(tmp_path, monkeypatch):
    """Regression for the old reopening-only exception. Every ordinary start now proceeds."""
    async def body(h, client):
        from assistant_lane_rulings import AssistantLaneRulings
        from commissioner_capacity import CommissionerCapacity
        from home_handover import drain
        from spawnctl import SpawnCtl
        from test_assistant_composite_addressing import SEAT_A, SEAT_B
        from test_assistant_home_protection import seat as connected
        from test_one_way_threads import LANE, lanes
        from test_spawn_idempotency_key_honoring import _TokenTmux, _native_machine
        from test_thread_direct import install_transcript
        from test_thread_home_route import query, rpc
        from test_thread_leads import seat as open_seat

        class NativePane(_TokenTmux):
            async def capture(self, name):
                return "❯\n⏵⏵ bypass permissions"

        pane = NativePane()
        ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))
        ctl.start_threads = StartThreads(h.ledger)
        ctl.commissioner_claim = CommissionerCapacity(h.server).prepare_claim
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        monkeypatch.setattr(h.server, "lane_rulings", AssistantLaneRulings(h.server))
        # Its own pass writes the same saved keys as this test, at any moment. The test runs the pass itself.
        monkeypatch.setattr(h.server.lane_rulings, "_ensure_worker", lambda: None)
        await h.server.lane_rulings._check_authority_loss()

        async def command(*args):
            return await desk_command(h, tmp_path, *args)

        async def start(key, thread, message, *more, role="planner"):
            return await command("spawn", "--thread", thread, "--home-message-id", message, "--role", role,
                                 "--provider", "claude", "--objective", "Lead the thread", "--idempotency-key", key, *more)

        async def change(sql):
            def write(conn):
                with conn:
                    conn.execute(sql)
            await h.store.submit(write)

        await h.store.submit(lanes(LANE))
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        async with connected(h, SEAT_A):
            await open_seat(h, "fixture:first")
            closed = (await rpc(h, "thread.open", h.desk, title="Balcony", lead="fixture:first", home_lane=LANE))["thread_id"]
            await rpc(h, "thread.finish", thread_id=closed)
            row, own = await say(h, client, "ongoing")
            await classify(h, row, own, {"places": [h.thread]})
            await drain(h.ledger)
            await say(h, client, "open it again")
            for number, (name, trace) in enumerate(CHOSEN.items()):
                kept = await query(h, "SELECT k,v FROM kv")
                await change(trace.replace("INSERT", "INSERT OR REPLACE", 1))
                held = await start(f"held-{number}", closed, "open it again")
                assert held["type"] == "spawn.pending_ruling", (name, held)
                await change("DELETE FROM v2_assistant_lane_rulings")
                await change("DELETE FROM kv WHERE k GLOB 'assistant.authority.*' OR k='assistant.guidelines.advisor'")
                for saved in kept:
                    if saved["k"].startswith("assistant.authority."):
                        await change(f"INSERT INTO kv(k,v) VALUES ('{saved['k']}','{saved['v']}')")
            ordinary = await start("ordinary", h.thread, "ongoing")
            assert ordinary["type"] == "spawn.ok" and pane.created == 1, ordinary
            # A reopening that asks to go past a limit still waits.
            assert (await start("limit", closed, "open it again", "--pool-override-reason", "Needed", "--pool-authority-ref",
                                "none"))["type"] == "spawn.pending_ruling"
            assert (await start("cap", closed, "open it again", "--wip-override", "Needed", role="lead"))[
                "error_code"] == "wip_override_not_blocked"
            # An advisor chosen between the check and the reservation stops the start.
            with monkeypatch.context() as patch:
                spawn = ctl.spawn

                async def meanwhile(msg, host):
                    await change(CHOSEN["lost"])
                    return await spawn(msg, host)
                patch.setattr(ctl, "spawn", meanwhile)
                late = await start("late", closed, "open it again")
                assert late.get("error_code") == "spawn_advisor_chosen", late
            await change("DELETE FROM kv WHERE k='assistant.authority.stream_id'")
            assert pane.created == 1
            started = await start("again", closed, "open it again")
            assert started["type"] == "spawn.ok" and pane.created == 2, started
            await h.server.lane_rulings.tick()
            held = await query(h, "SELECT request_key FROM v2_assistant_lane_rulings WHERE state='pending'")
            assert {row["request_key"] for row in held} == {"spawn:limit"}
            revision = (await rpc(h, "thread.show", h.desk, thread_id=closed))["revision"]
            shown = await command("thread-ledger", "thread", "reopen", closed, "--lead", started["stream_id"], "--json",
                                  "--expected-revision", revision,
                                  "--reason", "Asked for", "--ruling-message-id", "open it again")
            assert (shown["state"], shown["lead"]["stream_id"]) == ("open", started["stream_id"]), shown
    journey_of(tmp_path, monkeypatch, body)
