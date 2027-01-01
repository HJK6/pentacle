"""Protected Home decisions and manual Chat opening through the daemon."""
import asyncio
import json

import pytest

import test_send_semantics
from store import Store
from test_assistant_home_protection import (
    COMPOSITE_CHAT, SEAT_A, SEAT_B, _run, clients, cutoff, enable, input_row, operator, prepare, rpc, seat,
)
import thread_tags

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
SWITCH = "assistant.home.discussions"
START = dict(kind="new_discussion", title="Explore colors", quotes=["Blue 🌊", "Green"], attachment_ids=[])
FIX = dict(kind="direct_action", reason="Only the label is misspelled.")
WORDS = "Blue 🌊 or Red? Green too. Fix the label."


CODEX = "codex/gpt-6.3-astra/high"


def home(tmp_path, monkeypatch, check, *, count=1, enabled=True, words=WORDS, media=None, planner_route=CODEX,
         status=False):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "home.db")))

    async def journey(h):
        h.composite.thread_ledger, h.filing = await prepare(h)
        await enable(h)
        await cutoff(h)
        for name in (thread_tags.PROTECTED_HOME, thread_tags.ENFORCE) + ((thread_tags.STATUS_ENFORCEMENT,) if status else ()):
            assert (await rpc(h, "setting.set", name=name, value="on"))["value"] == "on"
        # Exercise the independent discussion contract without requiring routing marks.
        await rpc(h, "setting.set", name=thread_tags.HOME_ROUTE, value="off")
        if planner_route:
            await rpc(h, "setting.set", name=thread_tags.PLANNER, value=planner_route)
        h.planner_provider = (planner_route or thread_tags.DEFAULTS[thread_tags.PLANNER]).split("/")[0]
        if enabled:
            assert (await rpc(h, "setting.set", name=SWITCH, value="enforce"))["value"] == "enforce"

        async def deliver(route):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            h.reader = devices[1][1]
            async with operator(h, devices[0][1]) as writer:
                for i in range(count):
                    saved = await writer.rpc("send", request_id=f"input-{i}", msg_id=f"m{i}",
                                             stream_id=COMPOSITE_CHAT, message=words, thread_home_v2=True, **(media or {}))
                    assert saved.get("receipt_id"), saved
            await h.composite._run_worker()
            route = await input_row(h, "m0")
            dispatch = route["dispatch_id"]
            tags = ["thread:" + json.loads(route["route_json"])["home_thread_id"], "idea"]
            async with seat(h, SEAT_A) as desk:
                async def classify(*decisions, revision=None):
                    inputs = {f"m{i}": dict(tags=tags, **({"home_decision": d} if d is not None else {}))
                              for i, d in enumerate(decisions)}
                    correction = {} if revision is None else dict(correct=True, expected_revision=revision)
                    return await desk("assistant.classify", dispatch_id=dispatch, request_id="classify:" + dispatch,
                                      inputs=inputs, **correction)

                async def publish(ack=False, message=None, **extra):
                    options = dict(response_state="acknowledged", publish_kind="status", message="Starting a discussion.") if ack else dict(
                        response_state="final", publish_kind="prose", message=message or "Finished.", owes="none")
                    return await desk("assistant.publish", request_id="publish:" + dispatch + (":ack" if ack else ""),
                                      composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                                      reply_to_message_id="m0", **options, **extra)

                await check(h, desk, dispatch, classify, publish)

    _run(tmp_path, journey, front_desk=True)


def planner(h, tmp_path, monkeypatch):
    from test_thread_spawn import _TokenTmux, _native_machine, SpawnCtl, install_transcript
    from test_codex_boot_ready import _pane
    pane = _TokenTmux()
    ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))
    from commissioner_capacity import CommissionerCapacity
    capacity = CommissionerCapacity(h.server)
    ctl.commissioner_claim = capacity.prepare_claim
    ctl.home_launch = capacity.home_launch
    ctl.commissioner_refusal = capacity.pane_collision_before_refusal
    monkeypatch.setattr(h.server, "spawnctl", ctl)
    spawn = h.server._on_spawn

    async def check_launch(msg):
        reply = await spawn(msg)
        assert reply["type"] == "spawn.ok", reply.get("type")
        return reply

    monkeypatch.setattr(h.server, "_on_spawn", check_launch)
    install_transcript(h, monkeypatch)

    async def capture(name):
        if h.planner_provider == "claude":
            return "❯\n⏵⏵ bypass permissions"
        return _pane("› Explain this code")

    monkeypatch.setattr(pane, "capture", capture)
    return pane


def planner_ends(conn, target, end):
    """Its provider refuses the turn, or its seat closes. Returns what `Agents.change` takes over."""
    import agent_stop

    with conn:
        if end == "closed":
            conn.execute("UPDATE sessions SET status='closed', closed_at=? WHERE host||':'||session_name=?",
                         (agent_stop.stamp(), target))
            return None, None
        seat = dict(conn.execute("SELECT s.*, g.generation AS session_generation FROM sessions s "
                                 "JOIN v2_session_generations g USING (host, session_name) "
                                 "WHERE s.host||':'||s.session_name=?", (target,)).fetchone())
        return None, agent_stop.store_stop(conn, seat, agent_stop.REFUSAL, code="policy", native="", model=None,
                                           effort=None, at=agent_stop.stamp())


def _open_starts(conn):
    return conn.execute("""SELECT * FROM v2_home_discussions WHERE stream_id=?
        AND stopped IS NULL AND completed_at IS NULL""", (COMPOSITE_CHAT,)).fetchall()


async def seeded_start(h, dispatch, classify, publish, *, count=1, selection=START):
    """Classify each input as a Start and acknowledge the group through the desk RPCs."""
    import home_discussion as discussion
    members = [f"m{i}" for i in range(count)]
    assert (await classify(*([selection] * count)))["status"] == "committed"
    assert (await publish(True, **(dict(reply_to_message_ids=members) if count > 1 else {})))["event_id"]

    def open_one(request, dispatch=dispatch):
        return discussion.open_chat(h.composite, dict(expected_revision=1, request_id=request),
                                    dispatch, SEAT_A, h.gen[SEAT_A])
    return open_one


def test_desk_discussions_with_registered_planner_ruling(tmp_path, monkeypatch):
    from thread_organization import _operator_reference

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        target = (await open_one("original"))["chat"]["stream_id"]
        verb = "thread_ledger.setting.set"
        key = "planner-ruling"
        registry = h.server.operator_credential_registry
        credential, envelope = registry.issue("pentacle")
        async with operator(h, envelope) as client:
            assert (await client.rpc(verb, name=SWITCH, value="off"))["value"] == "off"
            sent = await client.rpc("send", to_stream_id=target, request_id=key, optimistic_id="preview",
                                    text="Enable Home discussions")
            assert sent["submission_confirmed"]
        await h.filing.tick()
        assert not await input_row(h, key)
        assert await h.store.read_history(lambda c: _operator_reference(c, h.ledger, key, SEAT_A, registered=True))

        async def audit():
            return await h.store.read_feature(lambda c: [tuple(r) for r in c.execute("""
                SELECT actor,actor_generation,old_value,new_value,ruling_message_id,reason
                FROM v2_thread_status_setting_audit WHERE setting=? ORDER BY audit_id""", (SWITCH,))])

        ruling = dict(name=SWITCH, value="enforce", ruling_message_id=key, reason="Approved")
        for bad in (dict(reason=" "), dict(ruling_message_id="preview"), dict(ruling_message_id=None),
                    dict(name=thread_tags.PROTECTED_HOME, value="off")):
            assert (await desk(verb, **(ruling | bad)))["error_code"] == "thread_ledger_unauthorized"
        async with seat(h, SEAT_B) as other:
            assert (await other(verb, **ruling))["error_code"] == "thread_ledger_unauthorized"
            denied = await other(verb, name=SWITCH, value="off", reason="Pause")
            assert denied["error_code"] == "thread_ledger_unauthorized"
        before = await audit()
        assert before[-1] == ("operator:" + credential, None, "enforce", "off", None, "Direct operator setting")
        await rpc(h, "setting.set", name=thread_tags.ENFORCE, value="off")
        assert (await desk(verb, **ruling))["error_code"] == "home_discussion_policy_required"
        assert (await rpc(h, "setting.get", name=SWITCH))["value"] == "off"
        assert await audit() == before
        await rpc(h, "setting.set", name=thread_tags.ENFORCE, value="on")
        assert (await desk(verb, **dict(ruling, value="automatic")))["error_code"] == "thread_setting_invalid"
        for _ in range(2):
            enabled = await desk(verb, **ruling)
            assert enabled.get("value") == "enforce", enabled
        for change in (dict(reason="Changed"), dict(name=thread_tags.CLOSE_NOTICE, value="on")):
            assert (await desk(verb, **(ruling | change)))["error_code"] == "thread_status_setting_conflict"
        pause = dict(name=SWITCH, value="off", reason="Pause")
        for bad in (dict(reason=" "), dict(ruling_message_id="missing")):
            assert (await desk(verb, **(pause | bad)))["error_code"] == "thread_ledger_unauthorized"
        for _ in range(2):
            assert (await desk(verb, **pause))["value"] == "off"
        assert (await desk(verb, **ruling))["error_code"] == "thread_status_setting_conflict"
        registry.revoke(credential)
        assert (await desk(verb, **ruling))["error_code"] == "thread_ledger_unauthorized"
        assert await audit() == before + [(SEAT_A, h.gen[SEAT_A], "off", "enforce", key, "Approved"),
                                          (SEAT_A, h.gen[SEAT_A], "enforce", "off", None, "Pause")]
        assert pane.created == 1 and h.inputs_at(target) == 2

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("case", ["card", "prompt", "hold", "custom", "note", "contradiction", "relay",
                                  "title", "request", "options", "default", "owner", "proxy", "anonymous"])
def test_desk_discussions_with_approval_answer(tmp_path, monkeypatch, case):
    import sqlite3
    from contextlib import closing
    from test_question_contract_d3 import _ask
    from test_thread_assets import services
    from test_thread_direct import install_transcript
    from test_thread_record import opened

    async def journey(h, desk, dispatch, classify, publish):
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        await rpc(h, "setting.set", name=thread_tags.ASSET_WRITES, value="on")
        async with services(h, tmp_path) as (notify, _), seat(h, SEAT_B) as lead, operator(h, h.reader) as client:
            h.server.handlers.update(notify.wire_handlers())
            thread = await opened(h)
            await rpc(h, "thread.lead.set", thread_id=thread, stream=SEAT_B)
            qid = "approval"
            ask = _ask(qid, SEAT_B, body="Approve the reviewed plan and turn on Home idea discussions "
                       "once the instructions are ready?\n\nThe desk will start each discussion manually.",
                       options=[dict(label="Approve and enable", value="enable"),
                                dict(label="Keep discussions off", value="hold")])
            envelope = ask["envelope"]
            envelope.update(title="Enable Home idea discussions", allow_custom=True,
                            card=dict(v=1, kind="approval", subkind="permission", recommended="enable"))
            if case == "card":
                envelope["title"] += " with the team-reviewed rule"
            elif case == "title":
                envelope["title"] += " on a test server only"
            elif case == "request":
                envelope["body"] = "Do not turn on Home idea discussions."
            elif case == "options":
                envelope["options"][0]["label"] = "Keep discussions off"
            elif case == "default":
                envelope["default_action"] = "enable"
            asked = await lead("prompt.ask", thread_id=thread, from_stream_id=SEAT_B,
                               envelope=envelope, actions=ask["actions"])
            assert asked["type"] == "prompt.ask.ok", asked
            nid = asked["question"]["notification_id"]
            verb = "thread_ledger.setting.set"
            args = dict(name=SWITCH, value="enforce", ruling_message_id="answer:" + qid, reason="Instructions ready")

            async def refused(**changes):
                reply = await desk(verb, **(args | changes))
                assert reply.get("error_code") == "thread_ledger_unauthorized", reply

            await refused()  # A recommendation on an open card is never a ruling.
            if case == "prompt":
                install_transcript(h, monkeypatch)
                result = await client.rpc("prompt.answer", question_id=qid, selections=["enable"])
                assert result["type"] == "prompt.answer.ok", result
                assert await h.queue.drain_once(force=True) == 1
                assert (await notify._db.call("get_agent_question", qid))["state"] == "consumed"
            else:
                respond = desk if case == "relay" else client.rpc
                extra = {"custom": dict(custom_text="Wait"), "note": dict(note="Wait"),
                         "contradiction": dict(choice=False),
                         "relay": dict(actor_verified=True, actor_class="direct_operator")}.get(case, {})
                result = await respond("notification.resolve", notification_id=nid, action_kind="yes_no",
                                       by="operator", selections=["hold" if case == "hold" else "enable"], **extra)
                assert result["type"] == "notification.resolve.ok", result
            if case in ("owner", "proxy", "anonymous"):
                # The question still carries a good answer, but the linked proof no longer agrees.
                path = {"owner": "$.v2_answer_delivery.question_id", "proxy": "$.source",
                        "anonymous": "$.actor_client"}[case]
                with closing(sqlite3.connect(h.ledger.questions_path)) as db, db:
                    db.execute("UPDATE notifications SET resolution=json_set(resolution,?,?) WHERE notification_id=?",
                               (path, None if case == "anonymous" else "other", nid))
            if case not in ("card", "prompt"):
                await refused()
                assert (await rpc(h, "setting.get", name=SWITCH))["value"] == "off"
                assert not await h.store.read_feature(lambda c: c.execute(
                    "SELECT 1 FROM v2_thread_status_setting_audit WHERE setting=?", (SWITCH,)).fetchone())
                return
            await refused(reason=" ")
            await refused(value="off")
            await refused(name=thread_tags.CLOSE_CHECK, value="on")
            assert (await lead(verb, **args))["error_code"] == "thread_ledger_unauthorized"
            await rpc(h, "setting.set", name=thread_tags.ENFORCE, value="off")
            assert (await desk(verb, **args))["error_code"] == "home_discussion_policy_required"
            await rpc(h, "setting.set", name=thread_tags.ENFORCE, value="on")
            for _ in range(2):
                reply = await desk(verb, **args)
                assert reply.get("value") == "enforce", reply
            rows = await h.store.read_feature(lambda c: [tuple(r) for r in c.execute(
                "SELECT ruling_message_id,reason FROM v2_thread_status_setting_audit WHERE setting=?", (SWITCH,))])
            assert rows == [("answer:" + qid, "Instructions ready")]
            await refused(name=thread_tags.CLOSE_NOTICE, value="on")
            assert (await desk(verb, name=SWITCH, value="off", reason="Pause"))["value"] == "off"
            for alias in (qid, nid, "question:" + qid, "answer:" + nid):
                await refused(ruling_message_id=alias)
            assert (await desk(verb, **args))["error_code"] == "thread_status_setting_conflict"

    home(tmp_path, monkeypatch, journey, enabled=False)


@pytest.mark.parametrize("mode", ["observe", "on"])
@pytest.mark.usefixtures("legacy_home_decisions")
def test_desk_off_retires_a_marked_home_decision(tmp_path, monkeypatch, mode):
    from test_thread_home_route import mark, saved, switch

    async def journey(h, desk, dispatch, classify, publish):
        await switch(h, mode)
        assert (await classify(START))["error_code"] == "assistant_mark_required"
        route = await input_row(h, "m0")
        home_id = json.loads(route["route_json"])["home_thread_id"]
        fields = dict(tags=["thread:" + home_id, "idea"], **mark())

        async def decide(**extra):
            return await desk("assistant.classify", dispatch_id=dispatch, request_id="classify:" + dispatch,
                              inputs={"m0": fields | extra})

        assert (await decide())["error_code"] == "home_decision_required"
        assert (await decide(home_decision=START))["status"] == "committed"
        assert (await publish(True))["event_id"]
        assert (await saved(h, "m0"))["outcome"] == "none"
        off = await desk("thread_ledger.setting.set", name=SWITCH, value="off", reason="Pause")
        assert off.get("value") == "off", off
        await rpc(h, "setting.set", name=SWITCH, value="enforce")
        assert await h.store.read_feature(lambda c: c.execute(
            "SELECT stopped FROM v2_home_discussions WHERE dispatch_id=?", (dispatch,)).fetchone()[0]) == "disabled"
        assert (await saved(h, "m0"))["mode"] == mode and not h.tmux.inputs

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("route", [None, CODEX, "codex-only"])
def test_claim_race_and_delayed_filing(tmp_path, monkeypatch, route):
    """Exercise both installation defaults and a stored Codex choice."""
    import home_discussion as discussion
    from test_thread_direct import native_event

    async def journey(h, desk, dispatch, classify, publish):
        if route != CODEX:
            import machines
            claude = str(tmp_path / "absent") if route == "codex-only" else "/bin/echo"
            local = machines.MachineConfig("local", None, claude_bin=claude, codex_bin="/bin/echo")
            monkeypatch.setattr(machines, "load_machines", lambda: (local,))
            if route == "codex-only":
                h.planner_provider = "codex"
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        launch = h.server._on_spawn
        competing = []

        async def race(msg):
            if route == "codex-only":
                assert (msg["provider"], msg["model"], msg["effort"]) == tuple(CODEX.split("/"))
                assert not msg.get("account")
            with pytest.raises(ValueError, match="delivery_unconfirmed"):
                await open_one("competing")
            competing.append(msg["idempotency_key"])
            return await launch(msg)

        monkeypatch.setattr(h.server, "_on_spawn", race)
        send = h.server.comms.send

        async def deliver(msg):
            result = await send(msg)
            await h.filing.tick()
            target = msg["to_stream_id"]
            assert (await h.store.fetch_session(*target.split(":")))["visibility"] == "hidden"
            return result

        monkeypatch.setattr(h.server.comms, "send", deliver)
        result = await open_one("original")
        assert (await open_one("repeat")) == result
        assert len(competing) == pane.created == 1
        target = result["chat"]["stream_id"]
        assert h.inputs_at(target) == 1
        assert (await h.store.fetch_session(*target.split(":")))["visibility"] == "default"
        async with operator(h, h.reader) as reader:
            assert target in {s["stream_id"] for s in (await reader.rpc("list_sessions"))["active"]}
            page = await reader.rpc("thread_ledger.timeline", thread=result["thread_id"], full=True)
            assert [r["subject_kind"] for r in page["entries"]].count("direct_message") == 1, page
        await native_event(h, target, "Consider blue.", "assistant", "opening-answer")
        early = await h.store.read_history(lambda c: discussion.lookup(
            c, COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A], dispatch))
        assert "final_message" not in early["home_handoffs"][0]
        await h.filing.tick()
        info = await h.store.read_history(lambda c: discussion.lookup(
            c, COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A], dispatch))
        assert info["home_handoffs"][0]["final_message"].endswith("Consider blue.")
        monkeypatch.setattr(h.server.comms, "send", send)
        async with operator(h, h.reader) as reader:
            show = await reader.rpc("thread_ledger.thread.show", thread_id=result["thread_id"],
                                    include_context=True, append_protocol="composite_v2")
            assert show["lead"] == show["chat"] == result["chat"]
            follow = await reader.rpc("send", to_stream_id=target, request_id="public-followup",
                                      optimistic_id="public-followup", text="Which shade?")
            assert follow.get("submission_confirmed") and h.inputs_at(target) == 2, follow
            await h.filing.tick()
            page = await reader.rpc("thread_ledger.timeline", thread=result["thread_id"], full=True)
            assert [r["subject_kind"] for r in page["entries"]].count("direct_message") == 2
            assert not await input_row(h, "public-followup")

    home(tmp_path, monkeypatch, journey, planner_route=None if route == "codex-only" else route)


@pytest.mark.parametrize("break_at", ["not_started", "claim", "spawn", "off"])
def test_interrupted_start_remains_observable(tmp_path, monkeypatch, break_at):
    import home_discussion as discussion

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        if break_at == "claim":
            write = h.ledger.write

            async def cancel_after_commit(fn, **kwargs):
                await write(fn, **kwargs)
                raise asyncio.CancelledError

            with monkeypatch.context() as patch:
                patch.setattr(h.ledger, "write", cancel_after_commit)
                with pytest.raises(asyncio.CancelledError):
                    await open_one("claim")
            with pytest.raises(ValueError, match="delivery_unconfirmed"):
                await open_one("retry")
        elif break_at == "spawn":
            async def lost(msg):
                raise ConnectionError("fixture disconnect")
            monkeypatch.setattr(h.server, "_on_spawn", lost)
            with pytest.raises(ConnectionError):
                await open_one("lost")

        async def handoffs():
            return await h.store.read_history(lambda c: discussion.lookup(
                c, COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A], dispatch))

        if break_at == "off":
            await discussion._write(h.ledger, lambda c: discussion.switched_off(c, COMPOSITE_CHAT))
            assert await handoffs() == {}
            with pytest.raises(ValueError, match="home_discussion_not_pending"):
                await open_one("after-off")
        else:
            # The durable Start stays visible to the desk's pending-replies, with nothing pasted.
            item, = (await handoffs())["home_handoffs"]
            assert item["missing"] == ("start" if break_at == "not_started" else "planner"), item
            assert "notice_id" not in item and WORDS not in json.dumps(item)
        assert not pane.created and not h.tmux.inputs

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("ordinary_first", [True, False])
def test_delivery_ordering_does_not_depend_on_transcript_lag(tmp_path, monkeypatch, ordinary_first):
    import comms
    import test_thread_direct
    import thread_chat
    from sessions import VerbError

    async def journey(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        launch = thread_chat.launch
        stream = None

        async def other():
            return await h.comms.send(dict(
                request_id="competing-input", to_stream_id=stream, text="Independent input",
                _auth_context=dict(service_authenticated=True, service_actor="daemon:test")))

        async def intercept(*args):
            nonlocal stream
            session = await launch(*args)
            stream = session["stream_id"]
            if ordinary_first:
                async def delayed_echo(*unused):
                    pass
                with monkeypatch.context() as scope:
                    scope.setattr(test_thread_direct, "native_event", delayed_echo)
                    scope.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
                    result = await other()
                    assert not result["submission_confirmed"], result
            return session

        monkeypatch.setattr(thread_chat, "launch", intercept)
        if ordinary_first:
            with pytest.raises((ValueError, VerbError), match="home_discussion_opening_blocked"):
                await open_one("first")
            assert h.inputs_at(stream) == 1
            assert not await h.store.read_feature(lambda c: c.execute("SELECT 1 FROM v2_thread_chats").fetchone())
            return
        entered = asyncio.Event()
        resume = asyncio.Event()
        evidence = h.comms._submission_evidence

        async def hold(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                await resume.wait()
            return await evidence(*args, **kwargs)

        monkeypatch.setattr(h.comms, "_submission_evidence", hold)
        attempt = asyncio.create_task(open_one("first"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert (await asyncio.wait_for(other(), 3))["submission_confirmed"]
            assert h.inputs_at(stream) == 2
        finally:
            resume.set()
            result = await attempt
        assert result["receipt_id"]

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("case", ["tell", "other_birth"])
def test_an_earlier_possible_tell_blocks_the_opening(tmp_path, monkeypatch, case):
    """An armed tell to this planner birth refuses the paste. One bound to another birth does not."""
    import comms
    import test_thread_direct
    import thread_chat
    from sessions import VerbError

    async def journey(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        launch = thread_chat.launch
        stream = None

        async def intercept(*args):
            nonlocal stream
            session = await launch(*args)
            stream = session["stream_id"]
            if case == "tell":
                async def delayed_echo(*unused):
                    pass
                with monkeypatch.context() as scope:
                    scope.setattr(test_thread_direct, "native_event", delayed_echo)
                    scope.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
                    result = await h.comms.tell(dict(
                        tell_id="earlier-tell", to_stream_id=stream, text="Independent tell",
                        _auth_context=dict(service_authenticated=True, service_actor="daemon:test")))
                    assert not result["submission_confirmed"], result
            else:
                def older(conn):
                    with conn:
                        conn.execute("INSERT INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES(?,?,0)", (
                            "older-birth-tell", json.dumps({"delivery": dict(
                                to_stream_id=stream, proof_generation="older-generation",
                                proof_session_created_at="2000-01-01T00:00:00Z",
                                delivery_status="committed_pending_proof")})))
                await h.store.submit(older)
            return session

        monkeypatch.setattr(thread_chat, "launch", intercept)
        if case == "tell":
            with pytest.raises((ValueError, VerbError), match="home_discussion_opening_blocked"):
                await open_one("first")
            assert h.inputs_at(stream) == 1
            assert not await h.store.read_feature(lambda c: c.execute("SELECT 1 FROM v2_thread_chats").fetchone())
            return
        assert (await open_one("first"))["receipt_id"]
        assert h.inputs_at(stream) == 1

    home(tmp_path, monkeypatch, journey)


def test_a_tell_after_the_opening_claim_adds_no_home_paste(tmp_path, monkeypatch):
    """Reviewer pane diagnostic: a delayed tell right after the opening's send claim.

    Physical input is checked first, then USER events and Chats, and the failure code is printed."""
    import comms
    import home_discussion as discussion
    import test_thread_direct
    from sessions import VerbError

    async def journey(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        claim = h.store.claim_or_coalesce_send
        told = []

        async def after_claim(**kwargs):
            result = await claim(**kwargs)
            if kwargs["request_id"].startswith("home-input-") and not told:
                async def delayed_echo(*unused):
                    pass
                # Echo suppressed only for this tell.
                with monkeypatch.context() as scope:
                    scope.setattr(test_thread_direct, "native_event", delayed_echo)
                    scope.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
                    told.append(await asyncio.wait_for(h.comms.tell(dict(
                        tell_id="tell-after-claim", to_stream_id=kwargs["to_stream_id"], text="Independent tell",
                        _auth_context=dict(service_authenticated=True, service_actor="daemon:test"))), 10))
            return result

        monkeypatch.setattr(h.store, "claim_or_coalesce_send", after_claim)
        with pytest.raises((ValueError, VerbError)) as refused:
            await open_one("first")
        target = await h.store.read_feature(lambda c: c.execute(
            "SELECT target FROM v2_home_discussions WHERE dispatch_id=?", (dispatch,)).fetchone()[0])
        # Physical behavior first: only the tell reached the pane.
        assert h.inputs_at(target) == 1 and told and not told[0]["submission_confirmed"], (h.tmux.inputs, told)
        assert not [text for name, text in h.tmux.inputs if "Blue" in text], h.tmux.inputs
        users = await h.store.read_feature(lambda c: c.execute(
            """SELECT count(*) FROM session_event_tail WHERE stream_id=?
               AND json_extract(event_json,'$.kind')='USER'""", (target,)).fetchone()[0])
        chats = await h.store.read_feature(lambda c: c.execute("SELECT count(*) FROM v2_thread_chats").fetchone()[0])
        assert (users, chats) == (0, 0)
        code = getattr(refused.value, "code", None) or str(refused.value)
        receipt = await h.store.read_feature(lambda c: dict(c.execute(
            "SELECT state,delivery,reason FROM v2_send_receipts WHERE to_stream_id=? AND request_id LIKE 'home-input-%'"
            " ORDER BY rowid DESC LIMIT 1", (target,)).fetchone() or {}))
        print(f"pane diagnostic: failure_code={code} home_receipt={receipt}")
        # A known guard refusal before paste-buffer is not_started: the receipt never claims possible input.
        assert receipt == dict(state="not_landed", delivery="not_landed", reason="home_discussion_opening_blocked")
        assert code == "home_discussion_opening_blocked", code
        item, = (await h.store.read_history(lambda c: discussion.lookup(
            c, COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A], dispatch)))["home_handoffs"]
        assert (item["missing"], item["failure"]) == ("opening", "opening: " + code) and "command" not in item, item
        with pytest.raises(ValueError):
            await open_one("repeat")
        assert h.inputs_at(target) == 1, h.tmux.inputs

    home(tmp_path, monkeypatch, journey)


def test_recheck_authority_at_physical_spawn(tmp_path, monkeypatch):
    import home_discussion as discussion

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        policy = h.store.model_routing.launch
        effect = policy.effect
        reached = asyncio.Event()

        async def revoke(*args):
            await effect(*args)
            await discussion._write(h.ledger, lambda conn: discussion.switched_off(conn, COMPOSITE_CHAT))
            reached.set()

        monkeypatch.setattr(policy, "effect", revoke)
        with pytest.raises(ValueError, match="home_discussion_not_pending|thread_spawn_unavailable"):
            await open_one("revoked")
        assert reached.is_set() and pane.created == 0

    home(tmp_path, monkeypatch, journey)


def _pending(h, dispatch, actor=SEAT_A):
    import home_discussion as discussion
    return h.store.read_history(lambda c: discussion.lookup(c, COMPOSITE_CHAT, actor, h.gen[actor], dispatch))


def test_a_desk_over_its_seat_limit_still_opens_the_discussion(tmp_path, monkeypatch):
    """The operator's idea counts in the desk's number. The number never refuses it."""
    import commissioner_capacity as capacity

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        monkeypatch.setattr(capacity, "_limit", lambda: 16)
        monkeypatch.setattr(capacity, "_live_count", lambda *_: 29)
        target = (await open_one("original"))["chat"]["stream_id"]
        assert pane.created == 1 and h.inputs_at(target) == 1
        assert (await h.store.fetch_session(*target.split(":")))["commissioner_stream_id"] == SEAT_A
        # Only this start is free of the limit. Another service launch in the desk's name is not.
        check = capacity.CommissionerCapacity(h.server).prepare_claim(
            dict(parent_stream_id=SEAT_A, _auth_context=dict(service_authenticated=True, service_actor="daemon:other")),
            target_role="planner", restore_generation=None)
        with pytest.raises(capacity.VerbError) as refused:
            await h.store.read_history(lambda c: check(c, 0))
        assert refused.value.code == capacity.LIMIT_CODE

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("seat_started", [False, True])
def test_a_launch_that_ended_without_a_planner_can_be_repeated(tmp_path, monkeypatch, seat_started):
    """The same key finds the seat of a slow first launch, so a repeat never makes a second one."""
    import thread_chat
    from sessions import VerbError

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        launch = thread_chat.launch

        async def end_early(*args):
            if not seat_started:
                raise VerbError("spawn_frozen", "New seats are on hold")
            await launch(*args)
            raise ValueError("thread_spawn_pending")

        code = "thread_spawn_pending" if seat_started else "spawn_frozen"
        with monkeypatch.context() as scope:
            scope.setattr(thread_chat, "launch", end_early)
            for attempt in ("original", "again"):
                with pytest.raises((VerbError, ValueError)):
                    await open_one(attempt)
        item, = (await _pending(h, dispatch))["home_handoffs"]
        assert (item["missing"], item["failure"]) == ("planner", "launch: " + code), item
        assert item["command"].endswith(f"--dispatch-id {dispatch} --expected-revision 1")
        assert pane.created == int(seat_started) and not h.tmux.inputs

        competing = []

        async def race(*args):
            # A repeat in progress is one claim again. A third caller only reads.
            with pytest.raises(ValueError, match="delivery_unconfirmed"):
                await open_one("competing")
            competing.append(1)
            return await launch(*args)

        monkeypatch.setattr(thread_chat, "launch", race)
        result = await open_one("repeat")
        assert (await open_one("readback")) == result
        assert competing == [1] and pane.created == 1 and h.inputs_at(result["chat"]["stream_id"]) == 1

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("seat_started", [False, True])
def test_a_new_desk_repeats_only_while_no_planner_started(tmp_path, monkeypatch, seat_started):
    import home_discussion as discussion
    import store_host_transfer
    import thread_chat
    from sessions import VerbError

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        launch = thread_chat.launch

        async def end_early(*args):
            if seat_started:
                await launch(*args)
            raise VerbError("spawn_frozen", "New seats are on hold")

        with monkeypatch.context() as scope:
            scope.setattr(thread_chat, "launch", end_early)
            with pytest.raises(VerbError):
                await open_one("original")
        # What a committed host transfer leaves: B is the desk and the proven successor of A's reply pass.
        await h.move_to_b()
        monkeypatch.setattr(store_host_transfer, "successor", lambda conn, *owner: (SEAT_B, h.gen[SEAT_B]))

        def by_new_desk(request):
            return discussion.open_chat(h.composite, dict(expected_revision=1, request_id=request),
                                        dispatch, SEAT_B, h.gen[SEAT_B])

        def final(conn):
            discussion.check_final(conn, COMPOSITE_CHAT, ["m0"], dict(publish_kind="prose", message="By hand",
                                                                      response_state="final"))

        item, = (await _pending(h, dispatch, SEAT_B))["home_handoffs"]
        assert item["command"] and "blocked" not in item
        with pytest.raises(ValueError, match="home_discussion_open_required"):
            await h.store.read_history(final)
        if not seat_started:
            result = await by_new_desk("repeat")
            assert pane.created == 1 and h.inputs_at(result["chat"]["stream_id"]) == 1
            return
        with pytest.raises(VerbError) as refused:
            await by_new_desk("repeat")
        assert refused.value.code == "idempotency_key_conflict"
        item, = (await _pending(h, dispatch, SEAT_B))["home_handoffs"]
        assert (item["failure"], item["blocked"]) == ("launch: idempotency_key_conflict", "launch_lost")
        assert "command" not in item
        with pytest.raises(ValueError, match="delivery_unconfirmed"):
            await by_new_desk("again")
        # The desk is not stuck: it may answer the message itself.
        await h.store.read_history(final)
        assert pane.created == 1 and not h.tmux.inputs

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("change", ["withdrawn", "off", "opening"])
def test_a_repeat_needs_a_pending_start_without_a_planner(tmp_path, monkeypatch, change):
    import home_discussion as discussion
    import thread_chat
    from sessions import VerbError

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)

        async def refuse(*_, **__):
            raise VerbError("spawn_frozen", "New seats are on hold")

        with monkeypatch.context() as scope:
            scope.setattr(h.comms if change == "opening" else thread_chat, "send" if change == "opening" else "launch", refuse)
            with pytest.raises(VerbError):
                await open_one("original")
        if change != "opening":
            await discussion._write(h.ledger, lambda c: c.execute(
                "UPDATE v2_home_discussions SET stopped=?", ("disabled" if change == "off" else change,)))
            assert (await open_one("repeat"))["stopped"]
            assert await _pending(h, dispatch) == {}
        else:
            # The planner exists, so its first words may already be on their way.
            item, = (await _pending(h, dispatch))["home_handoffs"]
            assert (item["failure"], item["blocked"]) == ("opening: spawn_frozen", "opening_lost") and "command" not in item
            with pytest.raises(ValueError, match="delivery_unconfirmed"):
                await open_one("repeat")
        assert pane.created == int(change == "opening") and not h.tmux.inputs

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("loss", ["disconnect", "cancel", "successor"])
def test_lost_delivery_receipt_reconciles_without_another_paste(tmp_path, monkeypatch, loss):
    import home_discussion as discussion

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        send = h.comms.send
        error = asyncio.CancelledError if loss == "cancel" else ConnectionError

        async def lose(msg):
            await send(msg)
            raise error("reply lost")

        with monkeypatch.context() as scope:
            scope.setattr(h.comms, "send", lose)
            with pytest.raises(error):
                await open_one("initial")
        if loss == "successor":
            await h.move_to_b()
            with pytest.raises(ValueError, match="home_discussion_unauthorized"):
                await open_one("stale-desk")

            def open_one(request):
                return discussion.open_chat(h.composite, dict(expected_revision=1, request_id=request),
                                            dispatch, SEAT_B, h.gen[SEAT_B])
        result = await open_one("readback")
        assert result["receipt_id"] and result["thread_id"] in result["link"]
        assert (await open_one("repeat")) == result
        assert pane.created == 1 and h.inputs_at(result["chat"]["stream_id"]) == 1
    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("proof", ["late", "missing"])
def test_withheld_opening_proof_never_repeats_the_paste(tmp_path, monkeypatch, proof):
    import comms
    import home_discussion as discussion
    import test_thread_direct
    from sessions import VerbError

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        echo = test_thread_direct.native_event

        async def withheld(*unused):
            pass

        with monkeypatch.context() as scope:
            scope.setattr(test_thread_direct, "native_event", withheld)
            scope.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
            with pytest.raises((ValueError, VerbError), match="delivery_unconfirmed|proof|unconfirmed"):
                await open_one("first")
        target = await h.store.read_feature(lambda c: c.execute(
            "SELECT target FROM v2_home_discussions WHERE dispatch_id=?", (dispatch,)).fetchone()[0])
        assert h.inputs_at(target) == 1
        if proof == "late":
            name, text = h.tmux.inputs[-1]
            await echo(h, target, text, "user", "late-opening-echo")
            item, = (await h.store.read_history(lambda c: discussion.lookup(
                c, COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A], dispatch)))["home_handoffs"]
            # Proven delivery without registration offers only the same claim's readback.
            assert item["missing"] == "opening" and item["command"].endswith("--expected-revision 1")
            result = await open_one("readback")
            assert result["receipt_id"] and result["chat"]["stream_id"] == target
        else:
            with pytest.raises(ValueError, match="delivery_unconfirmed"):
                await open_one("readback")
            item, = (await h.store.read_history(lambda c: discussion.lookup(
                c, COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A], dispatch)))["home_handoffs"]
            assert (item["missing"], item["blocked"]) == ("opening", "opening_lost") and "command" not in item
        assert pane.created == 1 and h.inputs_at(target) == 1

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("late", ["before the desk answers", "after the desk answered"])
def test_the_desk_answers_when_the_first_turn_did_not_arrive(tmp_path, monkeypatch, late):
    import comms
    import test_thread_direct
    from sessions import VerbError

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        echo = test_thread_direct.native_event

        async def withheld(*unused):
            pass

        with monkeypatch.context() as scope:
            scope.setattr(test_thread_direct, "native_event", withheld)
            scope.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
            with pytest.raises((ValueError, VerbError)):
                await open_one("first")
        target = await h.store.read_feature(lambda c: c.execute(
            "SELECT target FROM v2_home_discussions WHERE dispatch_id=?", (dispatch,)).fetchone()[0])

        async def arrives():
            name, text = h.tmux.inputs[-1]
            await echo(h, target, text, "user", "late-opening-echo")
            await echo(h, target, "Late answer", "assistant", "late-answer")
            await h.filing.tick()

        if late == "before the desk answers":
            # The planner has the message after all. It owns the answer again.
            await arrives()
            assert "home_discussion_open_required" in str(await publish(message="By hand"))
            item, = (await _pending(h, dispatch))["home_handoffs"]
            assert item["command"] and "blocked" not in item
            result = await open_one("readback")
            assert result["chat"]["stream_id"] == target
        else:
            final = await publish(message="By hand")
            assert final["event_id"] and await _pending(h, dispatch) == {}
            await arrives()
            # The message has its answer. The late planner is not shown, adds no final and brings no other one.
            assert await _pending(h, dispatch) == {}
            with pytest.raises(ValueError, match="home_discussion_not_pending"):
                await open_one("again")
            second = await desk("assistant.publish", request_id="second", composite_stream_id=COMPOSITE_CHAT,
                                dispatch_id=dispatch, reply_to_message_id="m0", response_state="final",
                                publish_kind="prose", message="Late answer", owes="none")
            assert second["error_code"] == "assistant_direct_publication_identity_invalid"
            finals = await h.store.read_feature(lambda c: [row[0] for row in c.execute(
                "SELECT event_json FROM session_event_tail WHERE stream_id=?", (COMPOSITE_CHAT,))])
            assert sum("By hand" in row for row in finals) == 1 and not any("Late answer" in row for row in finals)
            assert h.sessions.get(target)["visibility"] == "hidden"
        assert pane.created == 1 and h.inputs_at(target) == 1

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("end", ["refused", "closed"])
@pytest.mark.parametrize("proof", ["proven", "missing"])
def test_the_desk_answers_when_the_planner_ended_before_its_thread(tmp_path, monkeypatch, end, proof):
    import comms
    import test_thread_direct

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        send = h.comms.send

        async def then_ends(msg):
            sent = await send(msg)
            target = msg["to_stream_id"]
            await h.store.agents.change(target, h.store.submit(lambda conn: planner_ends(conn, target, end)))
            return sent

        async def withheld(*unused):
            pass

        with monkeypatch.context() as scope:
            scope.setattr(h.comms, "send", then_ends)
            if proof == "missing":
                scope.setattr(test_thread_direct, "native_event", withheld)
                scope.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
            with pytest.raises(Exception):
                await open_one("first")
        # No repeat can register this planner, and none brings another one.
        with pytest.raises(Exception):
            await open_one("again")
        item, = (await _pending(h, dispatch))["home_handoffs"]
        assert item["blocked"] == ("planner_refused" if end == "refused" else "planner_unavailable")
        assert "command" not in item and item["thread_id"] is None
        assert ("no other agent" in item.get("instruction", "")) == (end == "refused")
        final = await publish(message="By hand")
        assert final.get("event_id"), final
        assert await _pending(h, dispatch) == {}
        with pytest.raises(ValueError, match="home_discussion_(not_pending|delivery_unconfirmed)"):
            await open_one("after the answer")
        assert pane.created == 1

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("incident", ["second_input", "wrong_reply", "stale", "ordinary"])
def test_only_verified_planner_answer_closes_a_start(tmp_path, monkeypatch, incident):
    import home_discussion as discussion
    from test_thread_direct import native_event, close_lead

    async def journey(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        result = await open_one("request")
        target = result["chat"]["stream_id"]
        if incident == "second_input":
            await native_event(h, target, "Different question", "user", "another-input")
        await native_event(h, target, "First answer", "assistant", "first-answer")
        await h.filing.tick()
        if incident == "stale":
            await close_lead(h, result["chat"])
        text = f'From the planner · [Open thread]({result["link"]})\n\nFirst answer'
        if incident == "wrong_reply":
            text += " with additions"

        def verify(conn):
            with conn:
                discussion.check_final(conn, COMPOSITE_CHAT, ["m0"],
                                       dict(response_state="final", publish_kind="prose", message=text))
        if incident == "ordinary":
            await h.ledger.write(verify)
            assert not await h.store.read_feature(lambda c: list(_open_starts(c)))
        else:
            with pytest.raises(ValueError, match="home_discussion_answer_required"):
                await h.ledger.write(verify)
            assert len(await h.store.read_feature(lambda c: list(_open_starts(c)))) == 1

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("status", [False, True])
def test_status_enforcement_switches_freely_while_home_runs(tmp_path, monkeypatch, status):
    """Home needs no status marks, so the operator may switch them either way between ack and launch."""
    import home_discussion as discussion
    from test_thread_direct import native_event

    async def journey(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        value = "off" if status else "on"
        assert (await rpc(h, "setting.set", name=thread_tags.STATUS_ENFORCEMENT, value=value))["value"] == value
        result = await open_one("request")
        await native_event(h, result["chat"]["stream_id"], "First answer", "assistant", "first-answer")
        await h.filing.tick()
        text = f'From the planner · [Open thread]({result["link"]})\n\nFirst answer'

        def verify(conn):
            with conn:
                discussion.check_final(conn, COMPOSITE_CHAT, ["m0"],
                                       dict(response_state="final", publish_kind="prose", message=text))
        await h.ledger.write(verify)
        assert not await h.store.read_feature(lambda c: list(_open_starts(c)))

    home(tmp_path, monkeypatch, journey, status=status)


def test_shared_ack_keeps_two_independent_openings(tmp_path, monkeypatch):
    from test_thread_direct import native_event
    import home_discussion as discussion

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish, count=2)
        second = (await input_row(h, "m1"))["dispatch_id"]
        first = await open_one("one")
        other = await open_one("two", second)
        assert first["thread_id"] != other["thread_id"] and pane.created == 2
        assert first["receipt_id"] != other["receipt_id"]
        for i, result in enumerate([first, other]):
            await native_event(h, result["chat"]["stream_id"], f"Answer {i}", "assistant", f"answer-{i}")

        await h.filing.tick()

        def close(conn):
            with conn:
                ack = json.loads(discussion.pending(conn, COMPOSITE_CHAT, "m0")["first_response_json"])
                assert ack["m0"]["event_id"] == ack["m1"]["event_id"]
                for i, result in enumerate([first, other]):
                    text = f'From the planner · [Open thread]({result["link"]})\n\nAnswer {i}'
                    payload = dict(response_state="final", publish_kind="prose", message=text)
                    if not i:
                        for invalid in (["m0", "m1"], ["m1"]):
                            with pytest.raises(ValueError, match="home_discussion_answer_required"):
                                discussion.check_final(conn, COMPOSITE_CHAT, invalid, payload)
                    discussion.check_final(conn, COMPOSITE_CHAT, [f"m{i}"], payload)
                    assert len(list(_open_starts(conn))) == 1 - i
        await h.ledger.write(close)

    home(tmp_path, monkeypatch, journey, count=2)


@pytest.mark.parametrize("media_kind,letters", [
    pytest.param("voice", 0, id="voice"),
    pytest.param("excerpt", 0, id="excerpt"),
    pytest.param("image", 0, id="image"),
    ("image", 398),
    ("image", 399),
])
def test_source_media_and_first_open(tmp_path, monkeypatch, media_kind, letters):
    """The space after a caption is delivered, so it counts toward the 400 characters of a summary request."""
    import message_summaries as summaries
    from test_message_summaries import reference_in
    from test_thread_direct import native_event
    caption = "x" * letters + " " if letters else ""
    voice = {"duration_s": 2.5}
    image = {"key": test_send_semantics.SHA, "mime": "image/png"}
    photo = media_kind == "image"
    media = {"attachments": [image]} if photo else {"meta": {"voice": voice}}
    selection = START if media_kind == "excerpt" else dict(
        kind="new_discussion", title="Look closer", whole=True, attachment_ids=[image["key"]] if photo else [])

    async def check(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        if letters:
            await rpc(h, "setting.set", name=thread_tags.MESSAGE_SUMMARY, value="on")
        open_one = await seeded_start(h, dispatch, classify, publish, selection=selection)
        result = await open_one("media")
        assert result.get("receipt_id"), result
        target = result["chat"]["stream_id"]
        row = await h.store.read_feature(lambda c: c.execute(
            "SELECT * FROM v2_send_receipts WHERE receipt_id=? ORDER BY rowid DESC", (result["receipt_id"],)).fetchone())
        assert json.loads(row["attachments_json"]) == ([image] if photo else [])
        assert json.loads(row["meta_json"]).get("voice") == (voice if media_kind == "voice" else None)
        assert row["display_text"] == (caption if photo else "Blue 🌊\n\nGreen" if media_kind == "excerpt" else WORDS)
        await native_event(h, target, "Consider a blue background.", "assistant", "first-answer")
        await h.filing.tick()
        async with operator(h, h.reader) as reader:
            page = await reader.rpc("thread_ledger.timeline", thread=result["thread_id"], full=True)
            assert sorted(r["subject_kind"] for r in page["entries"] if r["subject_kind"].startswith("direct_")) == [
                "direct_message", "direct_reply"], page
        assert pane.created == 1 and h.inputs_at(target) == 1
        if letters:
            wire, = [text for name, text in h.tmux.inputs if name == target.split(":")[1]]
            assert f"message: {caption}" in wire and wire.count("[summary-request-v1 ") == (letters == 399)
            shown = await h.store.fetch_session_event_tail(target, limit=10)
            assert [e["text"] for e in shown if e["kind"] == "USER"] == [caption]
            assert "summary-request" not in json.dumps(shown)
        if letters == 399:
            auth = {"token_verified": True, "stream_id": target, "session_generation": result["chat"]["generation"]}
            saved = await h.ledger.request(summaries.SAVE, {"reference": reference_in(wire), "text": "One point"}, auth)
            assert saved["summary"] == {"text": "One point", "revision": 1}

    home(tmp_path, monkeypatch, check, words=caption if photo else WORDS, media=media)


def test_switching_off_stops_the_start_and_reenable_starts_nothing(tmp_path, monkeypatch):
    import home_discussion as discussion

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        assert (await rpc(h, "setting.set", name=SWITCH, value="off"))["value"] == "off"
        assert (await rpc(h, "setting.set", name=SWITCH, value="enforce"))["value"] == "enforce"
        stopped = await h.store.read_feature(lambda c: c.execute(
            "SELECT stopped FROM v2_home_discussions WHERE dispatch_id=?", (dispatch,)).fetchone()[0])
        assert stopped == "disabled"
        assert await h.store.read_history(lambda c: discussion.lookup(
            c, COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A], dispatch)) == {}
        with pytest.raises(ValueError, match="home_discussion_not_pending"):
            await open_one("after-reenable")
        assert pane.created == 0 and not h.tmux.inputs

    home(tmp_path, monkeypatch, journey)


@pytest.mark.parametrize("race", ["correction", "withdrawal", "withdraw_cancel"])
def test_correction_and_withdrawal_race_the_claim(tmp_path, monkeypatch, race):
    import home_discussion as discussion
    import thread_chat

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        assert (await classify(START, FIX))["status"] == "committed"
        assert (await publish(True, reply_to_message_ids=["m0", "m1"]))["event_id"]
        launch = thread_chat.launch
        seen = {}

        def request(**extra):
            return discussion.open_chat(h.composite, dict(expected_revision=1, **extra), dispatch, SEAT_A, h.gen[SEAT_A])

        async def racing(*args):
            session = await launch(*args)
            seen["target"] = session["stream_id"]
            if race == "correction":
                changed = dict(START, title="Explore other colors")
                seen["correction"] = await classify(changed, FIX, revision=1)
            else:
                seen["withdrawal"] = await request(request_id="withdraw", withdraw="message:m1",
                                                   reason="The operator changed course.")
                if race == "withdraw_cancel":
                    raise asyncio.CancelledError
            return session

        monkeypatch.setattr(thread_chat, "launch", racing)
        if race == "correction":
            result = await request(request_id="open")
            # An acknowledged Start is never silently re-selected by a later correction.
            assert seen["correction"].get("error_code"), seen["correction"]
            assert result["receipt_id"] and h.inputs_at(seen["target"]) == 1
        else:
            error = asyncio.CancelledError if race == "withdraw_cancel" else ValueError
            with pytest.raises(error):
                await request(request_id="open")
            assert seen["withdrawal"]["withdrawn"]
            assert h.inputs_at(seen["target"]) == 0
            assert not await h.store.read_feature(lambda c: c.execute("SELECT 1 FROM v2_thread_chats").fetchone())
            repeat = await request(request_id="repeat")
            assert repeat["stopped"] == "withdrawn" and "receipt_id" not in repeat
            saved = await h.store.read_feature(lambda c: dict(c.execute(
                "SELECT * FROM v2_home_discussions WHERE input_id='m0'").fetchone()))
            assert json.loads(saved["withdrawal"])["reference"] == "message:m1" and saved["claimed_at"]
            assert await h.store.read_history(lambda c: discussion.lookup(
                c, COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A], dispatch)) == {}
        assert pane.created == 1

    home(tmp_path, monkeypatch, journey, count=2)
