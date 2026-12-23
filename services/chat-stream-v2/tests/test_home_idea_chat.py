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


@pytest.mark.parametrize("route", [None, CODEX])
def test_claim_race_and_delayed_filing(tmp_path, monkeypatch, route):
    """Exercise the launch boundary with the default Claude and a configured Codex planner."""
    import home_discussion as discussion
    from test_thread_direct import native_event

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        launch = h.server._on_spawn
        competing = []

        async def race(msg):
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

    home(tmp_path, monkeypatch, journey, planner_route=route)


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
        assert (item["missing"], item["failure"]) == ("opening", "opening") and "command" not in item, item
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
            assert item["missing"] == "opening" and "command" not in item
        assert pane.created == 1 and h.inputs_at(target) == 1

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


@pytest.mark.parametrize("media_kind", ["voice", "excerpt", "image"])
def test_source_media_and_first_open(tmp_path, monkeypatch, media_kind):
    from test_thread_direct import native_event
    voice = {"duration_s": 2.5}
    image = {"key": test_send_semantics.SHA, "mime": "image/png"}
    photo = media_kind == "image"
    media = {"attachments": [image]} if photo else {"meta": {"voice": voice}}
    selection = START if media_kind == "excerpt" else dict(
        kind="new_discussion", title="Look closer", whole=True, attachment_ids=[image["key"]] if photo else [])

    async def check(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish, selection=selection)
        result = await open_one("media")
        assert result.get("receipt_id"), result
        target = result["chat"]["stream_id"]
        row = await h.store.read_feature(lambda c: c.execute(
            "SELECT * FROM v2_send_receipts WHERE receipt_id=? ORDER BY rowid DESC", (result["receipt_id"],)).fetchone())
        assert json.loads(row["attachments_json"]) == ([image] if photo else [])
        assert json.loads(row["meta_json"]).get("voice") == (voice if media_kind == "voice" else None)
        assert row["display_text"] == ("" if photo else "Blue 🌊\n\nGreen" if media_kind == "excerpt" else WORDS)
        await native_event(h, target, "Consider a blue background.", "assistant", "first-answer")
        await h.filing.tick()
        async with operator(h, h.reader) as reader:
            page = await reader.rpc("thread_ledger.timeline", thread=result["thread_id"], full=True)
            assert sorted(r["subject_kind"] for r in page["entries"] if r["subject_kind"].startswith("direct_")) == [
                "direct_message", "direct_reply"], page
        assert pane.created == 1 and h.inputs_at(target) == 1

    home(tmp_path, monkeypatch, check, words="" if photo else WORDS, media=media)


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
