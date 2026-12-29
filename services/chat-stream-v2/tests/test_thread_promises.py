"""Explicit, dated follow-ups use the normal thread writer and the existing due pass."""
import pytest

from test_assistant_owed import ROOT, UNFILED, reply, owed
from test_owed_followup import setup, tick, notices as all_notices, deliver_notices
from test_thread_leads import NEXT, seat
from test_thread_posts import prepare
from test_thread_post_wire import mode
from test_thread_publish_tags import run
from test_thread_registry import command, opened

SWITCH = "PENTACLE_THREAD_PROMISES_ENABLED"

@pytest.fixture(autouse=True)
def activated_store(request, monkeypatch):
    # The migration test below uses a real cutover. Isolate the writer tests from the home adapter.
    if not request.node.name.startswith(("test_dated_adoption", "test_enablement")):
        monkeypatch.setattr("thread_promises.ready", lambda conn, stream, store: True)

async def start(h):
    clock = setup(h)
    await prepare(h)
    await mode(h, "reply")
    return clock

async def post(h, key, message="The link will follow.", **fields):
    return await command(h, "post", h.thread, caller=h.lead, key=key, message=message, **fields)

async def notices(h):
    return [row for row in await all_notices(h) if row["kind"] == "owed_due"]


async def pending(h):
    return (await command(h, "show", h.thread, caller=h.lead)).get("promises", [])

def test_thread_update_reassignment_and_result(tmp_path, monkeypatch):
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        clock = await start(h)
        flags = dict(owes="Send link", owes_due="+1h")
        first = await post(h, "plan", **flags)
        oid = first["owed_id"]
        assert first["next_check_in"] in (await h.answers())[-1]["text"]
        assert (await post(h, "plan", **flags))["owed_id"] == oid
        assert len(await h.answers()) == 1
        clock.at(first["next_check_in"])
        clock.advance(-1)
        await tick(h)
        assert not await notices(h)
        clock.advance(1)
        await tick(h)
        notice, = await notices(h)
        assert notice["recipient_stream_id"] == h.lead["stream_id"]
        assert len(await deliver_notices(h)) == 1
        prior = h.lead
        h.lead = await seat(h, NEXT)
        from test_assistant_owed import auth
        assigned = await command(h, "lead.set", h.thread, stream=NEXT, caller=auth(h))
        assert assigned.get("promises") == await pending(h)
        assert all(part in assigned["text"] for part in (oid, "r1", "Overdue", first["next_check_in"]))
        await tick(h)
        assert len(await notices(h)) == 1
        with pytest.raises(ValueError):
            await command(h, "post", h.thread, caller=prior, key="lost", message="sent", closes=[oid])
        due, = await pending(h)
        assert due["overdue"] and due["revision"] == 1
        current = await h.composite.owed.request("show", {"owed_id": oid}, h.lead)
        assert current["item"]["owed_id"] == oid
        for caller in (prior, dict(h.lead, scoped_principal=True), dict(h.lead, session_generation="stale")):
            with pytest.raises(ValueError):
                await h.composite.owed.request("show", {"owed_id": oid}, caller)
        with pytest.raises(ValueError):
            await h.composite.owed.request("list", {}, h.lead)
        for when in (None, "+0m", "bad", "2000-01-01T00:00:00Z", "2099-03-30x12:10Z", "2099-03-30T12:10+00:77", "+99999999999999h"):
            with pytest.raises(ValueError, match="assistant_owed_due_invalid"):
                await post(h, "delay", "Still building.", updates=oid, expected_revision=1, owes_due=when)
        delay = dict(updates=oid, expected_revision=1, owes_due="+2h")
        updated = await post(h, "delay", "Still building.", **delay)
        assert updated["owed_id"] == oid and updated["revision"] == 2
        assert (await post(h, "delay", "Still building.", **delay))["duplicate"]
        with pytest.raises(ValueError, match="revision"):
            await post(h, "race", "Old update", **delay)
        assert not (await pending(h))[0]["overdue"]
        assert len(await h.answers()) == 2
        result = await post(h, "sent", "Here is the link", closes=[oid], expected_revision=2)
        assert result["closed_owed_ids"] == [oid]
        again = await post(h, "sent", "Here is the link", closes=[oid], expected_revision=2)
        assert again["duplicate"] and again["event_id"] == result["event_id"]
        assert not await pending(h) and len(await h.answers()) == 3
        clock.advance(8000)
        await tick(h)
        assert len(await notices(h)) == 1
    run(tmp_path, body)

@pytest.mark.parametrize("proof", ["delivered", "not_landed", "unknown", "never_attempted"])
def test_handoff_reconciles_original_notice_before_retargeting(tmp_path, monkeypatch, proof):
    import json
    from thread_promise_notices import admission
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        clock = await start(h)
        opened = await post(h, "open", owes="Link", owes_due="+1h")
        clock.at(opened["next_check_in"])
        await tick(h)
        old, = await notices(h)
        gate = admission(h.composite.owed, old, json.loads(old["metadata"]))
        target = dict(to_stream_id=h.lead["stream_id"],
                      notification_answer_generation=h.lead["session_generation"])
        assert not await h.store.submit(lambda c: gate(c, old["tell_id"], target))
        if proof != "never_attempted":
            claim = await h.store.claim_outbound_notice(old["notice_id"], owner="worker", lease_s=60, force=True)
            gate = admission(h.composite.owed, claim, json.loads(claim["metadata"]))
            assert await h.store.submit(lambda c: gate(c, old["tell_id"], target))

        def attempt(conn):
            with conn:
                if proof != "never_attempted":
                    conn.execute("""UPDATE v2_outbound_notices SET lease_owner=NULL,lease_until=NULL,terminal_at='2030-01-01'
                        WHERE notice_id=?""", (old["notice_id"],))
                if proof in {"delivered", "not_landed"}:
                    conn.execute("INSERT INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES(?,?,0)",
                                 (old["tell_id"], json.dumps({"delivery": dict(target, delivery_status=proof)})))
        await h.store.submit(attempt)
        await command(h, "lead.clear", h.thread)
        await tick(h)
        assert len(await notices(h)) == 1
        h.lead = await seat(h, NEXT)
        await command(h, "lead.set", h.thread, stream=NEXT)
        assert not await h.store.submit(lambda c: gate(c, old["tell_id"], target))
        assert await h.composite.owed.guard(old) is not None
        await tick(h)
        await tick(h)
        queued = await notices(h)
        if proof in {"never_attempted", "not_landed"}:
            assert len(queued) == 2 and queued[-1]["recipient_stream_id"] == NEXT
        else:
            assert len(queued) == 1
        assert (await pending(h))[0]["overdue"]
    run(tmp_path, body)

@pytest.mark.parametrize("landed", [False, True])
def test_dated_adoption_atomic_replay_and_pause(tmp_path, monkeypatch, landed):
    import thread_promises
    from test_assistant_owed import note, auth
    from test_owed_followup import remind

    async def body(h):
        clock = setup(h)
        request = reply(h, await h.route("old"), owes="Send the build", **UNFILED)
        first = await h.composite.publish(request, actor_stream_id=ROOT)
        oid = first["owed_id"]
        task = await remind(h, "task", at="+1h")
        monkeypatch.setattr(thread_promises, "home", lambda c, s, t, ids=(): "home" if t == "home" else None)
        with pytest.raises(ValueError, match="unauthorized"):
            await h.composite.owed.request("reconcile", {}, dict(auth(h), scoped_principal=True))
        blocked = await owed(h, "reconcile")
        assert blocked["blocked"] == [oid] and blocked["tasks"] == 1
        assert not await notices(h)
        due = "2034-01-01T10:00:00Z"
        progress = dict(note(h, "progress", ref="owed:" + oid, **UNFILED), message=f"{oid} {due}")
        await h.composite.publish(progress, actor_stream_id=ROOT)
        assert (await h.composite.publish(progress, actor_stream_id=ROOT))["duplicate"]
        def set_home(conn):
            with conn:
                conn.execute("""UPDATE v2_assistant_composite_publications
                    SET canonical_payload_json=json_set(canonical_payload_json,'$.thread_id','home')""")
        await h.store.submit(set_home)
        entry = dict(opening=request["request_id"], due=due, publication="progress", thread_id="home")
        async def inspect(**changes):
            return await owed(h, "reconcile", mapping={oid: dict(entry, **changes)})
        assert (await inspect(thread_id="another"))["blocked"] == [oid]
        assert (await inspect(due="2034-01-02T10:00:00Z"))["blocked"] == [oid]
        plan = await inspect()
        assert not plan["blocked"] and plan["open"] == 1
        assert (await owed(h, "show", owed_id=oid))["item"]["due_at"] is None
        await h.route("another")
        other = (await owed(h, "open", label="duplicate", message_id="another"))["item"]
        with pytest.raises(ValueError, match="changed"):
            await owed(h, "reconcile", mapping={oid: entry}, apply_digest=plan["digest"])
        await owed(h, "close", owed_id=other["owed_id"], void=True, reason="Duplicate opened by mistake")
        import json
        from store_routing import _insert_outbound_notice_conn
        def receipt(conn, status):
            with conn:
                _insert_outbound_notice_conn(conn, notice_id="old-due", kind="owed_due", dedupe_key="old-due",
                    recipient_stream_id=ROOT, tell_id="old-tell", body="old reminder", source_stream_id=h.composite.config.stream_id,
                    episode_id=oid, metadata={"owed_id":oid,"generation":"old-generation"})
                conn.execute("UPDATE v2_outbound_notices SET attempts=1,terminal_at='2030' WHERE notice_id='old-due'")
                delivery = dict(delivery_status=status, to_stream_id=ROOT, notification_answer_generation="old-generation")
                conn.execute("INSERT OR REPLACE INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES(?,?,0)",
                             ("old-tell",json.dumps(dict(delivery=delivery))))
        await h.store.submit(lambda c: receipt(c,"proof_unavailable"))
        assert (await inspect())["blocked"] == [oid]
        await h.store.submit(lambda c: receipt(c,"delivered"))
        confirmed = await inspect()
        assert not confirmed["blocked"]
        await h.store.submit(lambda c: receipt(c,"not_landed"))
        plan = await inspect()
        assert not plan["blocked"] and confirmed["digest"] != plan["digest"]
        with pytest.raises(ValueError, match="changed"):
            await owed(h, "reconcile", mapping={oid: entry}, apply_digest=confirmed["digest"])
        if landed:
            await h.store.submit(lambda c: receipt(c,"delivered"))
            plan = await inspect()
        assert plan["closed"] == 1
        apply = dict(mapping={oid: entry}, apply_digest=plan["digest"])
        monkeypatch.setattr(thread_promises, "writer_settings", lambda conn: False)
        with pytest.raises(ValueError, match="home_not_ready"):
            await owed(h, "reconcile", **apply)
        monkeypatch.setattr(thread_promises, "writer_settings", lambda conn: True)
        monkeypatch.setattr("thread_promise_migration.verified_desk", lambda *args: True)
        result = await owed(h, "reconcile", **apply)
        assert result["imported"] == [oid] and await owed(h, "reconcile", **apply) == result
        assert (await owed(h, "show", owed_id=task["owed_id"]))["item"]["due_at"] == task["due_at"]
        with pytest.raises(ValueError, match="direct_required"):
            await owed(h, "open", label="legacy", message_id="another")
        clock.at(due)
        await tick(h)
        assert not [n for n in await notices(h) if n["notice_id"] != "old-due"]
        monkeypatch.setenv(SWITCH, "1")
        await tick(h)
        assert len([n for n in await notices(h) if n["notice_id"] != "old-due"]) == int(not landed)
        item = (await owed(h, "show", owed_id=oid))["item"]
        assert item["thread_id"] == "home" and item["revision"] == 1 and item["overdue"]
        monkeypatch.delenv(SWITCH)
        await tick(h)
        active = [n for n in await notices(h) if n["notice_id"] != "old-due"]
        assert len(active) == int(not landed)
        if active:
            assert await h.composite.owed.guard(active[0])
    run(tmp_path, body)

def test_enablement_alone_cannot_start_writers(tmp_path, monkeypatch):
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        await start(h)
        with pytest.raises(ValueError, match="cutover_required"):
            await post(h, "open", owes="Link", owes_due="+1h")
        assert not await h.answers()
    run(tmp_path, body)

@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.retired_evolution_path
def test_deferred_promise_recovers_without_rehoming(tmp_path, monkeypatch, retain):
    from test_thread_lifecycle import decision
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        clock = await start(h)
        first = await post(h, "check", owes="Link", owes_due="+1h")
        oid = first["owed_id"]
        if retain:
            from test_thread_registry import OPERATOR
            from test_thread_brief import LANE, GOAL, seed_brief
            await h.store.submit(seed_brief)
            await command(h, "file", h.thread, home_lane=LANE, goal=GOAL, expected_filing=0)
            await h.ledger.request("setting.set", dict(name="thread.append.v2.enabled", value="on"), OPERATOR)
            with pytest.raises(ValueError, match="thread_promise_pending"):
                await decision(h, "park", h.thread, "return", due_at="2099-02-01T00:00:00Z")
        other = await opened(h, "Other")
        with pytest.raises(ValueError, match="thread_promise_pending"):
            await command(h, "merge.preview", h.thread, survivor_id=other)
        await decision(h, "defer", h.thread, "later", due_at="2099-02-01T00:00:00Z")
        clock.at(first["next_check_in"])
        await tick(h)
        import thread_leads
        retained = await h.store.submit(lambda c: thread_leads.current_assignment(c, h.thread, settling=True)
                                        if hasattr(thread_leads, "current_assignment") else None)
        # A scheduled deferral retains its lead whether or not the thread is filed.
        assert retained
        assert (await pending(h))[0]["overdue"]
        if retain:
            for scope in (dict(lane=LANE), dict(goal=GOAL)):
                summary = await h.ledger.request("brief", scope, h.lead)
                assert oid in summary["text"] and "Overdue" in summary["text"]
            with pytest.raises(ValueError):
                await h.ledger.request("brief", dict(goal=GOAL + "-unrelated"), h.lead)
            with pytest.raises(ValueError):
                await h.ledger.request("brief", dict(lane=LANE), dict(h.lead, session_generation="wrong"))
        with pytest.raises(ValueError):
            await command(h, "show", h.thread, caller=dict(h.lead, session_generation="wrong"))
        with pytest.raises(ValueError):
            await post(h, "deferred", closes=[oid], expected_revision=1)
        queued = await notices(h)
        assert [r["recipient_stream_id"] for r in queued] == [retained["stream_id"]]
        assert (await command(h, "review"))["overdue"] == [
            dict(owed_id=oid, due_at=first["next_check_in"], thread_id=h.thread)]
        with pytest.raises(ValueError):
            await command(h, "reopen", h.thread, caller=h.lead)
        await decision(h, "reopen", h.thread, "resume")
        h.lead = await seat(h, NEXT)
        await command(h, "lead.set", h.thread, stream=NEXT)
        await tick(h)
        notice, = [n for n in await notices(h) if not n["terminal_at"]]
        assert notice["recipient_stream_id"] == NEXT
        await mode(h, "post")
        with pytest.raises(ValueError, match="unavailable"):
            await post(h, "answer", closes=[oid], expected_revision=1)
        assert (await pending(h))[0]["overdue"]
        await mode(h, "reply")
        await post(h, "answer", closes=[oid], expected_revision=1)
        assert not (await command(h, "review"))["overdue"]
    run(tmp_path, body)

def test_race_between_update_and_settlement(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        await start(h)
        first = await post(h, "check", owes="Link", owes_due="+1h")
        oid = first["owed_id"]
        outcomes = await asyncio.gather(
            post(h, "delay", updates=oid, expected_revision=1, owes_due="+2h"),
            post(h, "done", closes=[oid], expected_revision=1), return_exceptions=True)
        assert sum(isinstance(o, ValueError) for o in outcomes) == 1
        assert len(await h.answers()) == 2
        if isinstance(outcomes[0], dict):
            assert (await pending(h))[0]["revision"] == 2
        else:
            assert not await pending(h)
    run(tmp_path, body)

def test_marker_read_is_scoped_to_current_publication(tmp_path, monkeypatch):
    from test_thread_registry import OPERATOR
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setattr("thread_promises.operator_home", lambda *a: "private-home")

    async def body(h):
        clock = await start(h)
        first = await post(h, "open", owes="Link", owes_due="+1h")
        async def read(auth=OPERATOR, **target):
            return await h.composite.owed.request("checkins", target or dict(thread_id=h.thread), auth)
        assert (await read())["checkins"] == [dict(publication_key=first["publication_key"],
                                                  due_at=first["next_check_in"], overdue=False)]
        clock.at(first["next_check_in"])
        assert (await read())["checkins"][0]["overdue"]
        for caller in (h.lead, dict(OPERATOR, scoped_principal=True), {}):
            with pytest.raises(ValueError):
                await read(caller)
        with pytest.raises(ValueError):
            await read(thread_id="private-home")
        assert not (await read(thread_id=await opened(h, "Original")))["checkins"]
        assert not (await read(home_stream_id=h.composite.config.stream_id))["checkins"]
        second = await post(h, "delayed", "Still building.", updates=first["owed_id"],
                            expected_revision=1, owes_due="+2h")
        assert (await read())["checkins"] == [dict(publication_key=second["publication_key"],
                                                  due_at=second["next_check_in"], overdue=False)]
        await post(h, "done", closes=[first["owed_id"]], expected_revision=2)
        assert not (await read())["checkins"]
    run(tmp_path, body)

@pytest.mark.parametrize("change", ["none", "update", "after_prepare", "reassign", "lost_proof", "late_proof", "crash_before_prepare"])
def test_real_notice_ingress_and_lost_proof(tmp_path, monkeypatch, change):
    from test_outbound_notices import _CodexNoticeTmux, _CodexNoticeSpawn, _DelayedUserProof
    from main import assemble_sessions
    from comms import Comms
    from test_thread_registry import configure
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        clock = setup(h)
        class GuardedPane(_CodexNoticeTmux):
            async def paste(self, target, body, *, before_body=None, **kwargs):
                if before_body:
                    await before_body()
                return await super().paste(target, body, **kwargs)

        tmux = GuardedPane()
        sessions = assemble_sessions(h.store, tmux=tmux, local_host="checkin-fixture")
        lead = await sessions.open("checkin-fixture", "parent", provider="codex")
        h.lead = dict(stream_id="checkin-fixture:parent", token_verified=True, session_generation=lead["session_generation"])
        await configure(h)
        await mode(h, "reply")
        h.thread = await opened(h, "Current")
        await command(h, "lead.set", h.thread, stream=h.lead["stream_id"])
        first = await post(h, "first", owes="Remind me", owes_due="+1h")
        clock.at(first["next_check_in"])
        await tick(h)
        row, = await notices(h)
        proof = _DelayedUserProof()
        proof.landed = change not in {"lost_proof", "late_proof"}
        if change == "late_proof":
            monkeypatch.setattr(h.queue, "_past_settle_deadline", lambda *_: True)
        if change == "crash_before_prepare":
            claimed = await h.store.claim_outbound_notice(row["notice_id"], owner="stopped-worker",
                                                           lease_s=30, force=True)
            assert claimed["attempts"] == 1
            def abandon(conn):
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (row["notice_id"],))
            await h.store.submit(abandon)
            assert not await h.queue.deliver_now(row["notice_id"])
            await tick(h)
            prior, row = await notices(h)
            assert prior["episode_id"] == row["episode_id"] and prior["tell_id"] != row["tell_id"]
        h.queue.comms = Comms(h.store, sessions, _CodexNoticeSpawn(tmux), submission_proof=proof)
        persist = h.store.put_tell_delivery
        async def race(*args, **options):
            if change == "update":
                await post(h, "new", "Delayed.", updates=first["owed_id"], expected_revision=1, owes_due="+2h")
            if change == "reassign":
                import thread_leads
                def move(conn):
                    with conn:
                        thread_leads.write_lead_clear(conn, h.thread, thread_leads.current_lead(conn, h.thread),
                                                      "operator:fixture", None)
                await h.store.submit(move)
            outcome = await persist(*args, **options)
            if change == "after_prepare" and options.get("promise_check"):
                await post(h, "new", "Delayed.", updates=first["owed_id"], expected_revision=1, owes_due="+2h")
            return outcome
        monkeypatch.setattr(h.store, "put_tell_delivery", race)
        delivered = await h.queue.deliver_now(row["notice_id"])
        current = (await notices(h))[-1]
        assert delivered == (change in {"none", "crash_before_prepare"}), current["last_error"]
        assert len(tmux.pastes) == int(change in {"none", "lost_proof", "late_proof", "crash_before_prepare"}), current["last_error"]
        if change in {"lost_proof", "late_proof"}:
            proof.landed = True
            assert await h.queue.deliver_now(row["notice_id"])
            assert len(tmux.pastes) == 1
        if change == "reassign":
            h.lead = await seat(h, NEXT)
            await command(h, "lead.set", h.thread, stream=NEXT)
            await tick(h)
            assert (await notices(h))[-1]["recipient_stream_id"] == NEXT
    run(tmp_path, body)

def test_survivor_keeps_a_single_promise_through_merge_and_undo(tmp_path, monkeypatch):
    from test_thread_lifecycle import decision
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        clock = await start(h)
        source = await opened(h, "Duplicate")
        first = await post(h, "plan", owes="Link", owes_due="+1h")
        plan = await command(h, "merge.preview", source, survivor_id=h.thread)
        await command(h, "merge", source, request_id="merge", reason="Duplicate",
                      survivor_id=h.thread, expected_revision=plan["expected_revision"],
                      expected_survivor_revision=plan["expected_survivor_revision"])
        clock.at(first["next_check_in"])
        await tick(h)
        assert len(await deliver_notices(h)) == 1
        active = await command(h, "show", h.thread)
        await decision(h, "merge.undo", source, "undo", survivor_id=h.thread,
                       expected_survivor_revision=active["revision"])
        await tick(h)
        assert len(await notices(h)) == 1
        assert not (await command(h, "show", source)).get("promises")
        due, = await pending(h)
        assert due["owed_id"] == first["owed_id"] and due["overdue"]
        await post(h, "sent", closes=[first["owed_id"]], expected_revision=1)
        assert not await pending(h)
    run(tmp_path, body)

def test_verified_desk_replacement_keeps_author_and_due_marker(tmp_path, monkeypatch):
    from test_assistant_owed import note
    from assistant_brief import Brief
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setattr("thread_promises.home", lambda *args: "home")

    async def body(h):
        clock = setup(h)
        source = await h.route("source")
        opening = note(h, "opening", ref="message:" + source["input_identity"], owes="Link", owes_due="+1h",
                       **UNFILED)
        result = await h.composite.publish(opening, actor_stream_id=ROOT)
        oid = result["owed_id"]
        clock.at(result["next_check_in"])
        await tick(h)
        assert len(await deliver_notices(h)) == 1
        replacement = await seat(h, NEXT)
        def rebind(conn):
            with conn:
                conn.execute("INSERT OR REPLACE INTO v2_assistant_direct_binding VALUES(?,?,?,?,?)",
                             (h.composite.config.name, NEXT, replacement["session_generation"], 1,
                              result["next_check_in"]))
        await h.store.submit(rebind)
        await tick(h)
        assert len(await notices(h)) == 1
        with pytest.raises(ValueError):
            await owed(h, "show", owed_id=oid)
        shown = await h.composite.owed.request("show", dict(owed_id=oid), replacement)
        assert shown["item"]["overdue"] and shown["item"]["actor_stream_id"] == ROOT
        section = await Brief(h.store, h.composite).owed(await h.composite.binding(), clock())
        assert oid in str(section) and "Overdue" in str(section)
        delivery = note(h, "sent", ref="owed:" + oid, closes=[oid], expected_revision=1, **UNFILED)
        with pytest.raises(ValueError):
            await h.composite.publish(delivery, actor_stream_id=ROOT)
        delivery["_auth_context"] = replacement
        final = await h.composite.publish(delivery, actor_stream_id=NEXT)
        assert final["closed_owed_ids"] == [oid]
    run(tmp_path, body)

@pytest.mark.retired_evolution_path
def test_deferred_desk_assignment_shows_only_its_promises_once(tmp_path, monkeypatch):
    from test_assistant_owed import auth
    from test_thread_registry import OPERATOR
    from test_thread_lifecycle import decision
    from test_thread_brief import LANE, GOAL, seed_brief
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        clock = await start(h)
        first = await post(h, "started", owes="Link", owes_due="+1h")
        oid = first["owed_id"]
        last = await post(h, "later", "Needs a build.", updates=oid, expected_revision=1, owes_due="+2h")
        await h.store.submit(seed_brief)
        await command(h, "file", h.thread, home_lane=LANE, goal=GOAL, expected_filing=0)
        await h.ledger.request("setting.set", dict(name="thread.append.v2.enabled", value="on"), OPERATOR)
        await decision(h, "defer", h.thread, "later", due_at="2099-02-01T00:00:00Z")
        clock.at(last["next_check_in"])
        await tick(h)
        assert len(await deliver_notices(h)) == 1
        old, h.lead = h.lead, await seat(h, NEXT)
        assigned = await command(h, "lead.set", h.thread, stream=NEXT, caller=auth(h))
        promises = await pending(h)
        assert [p["owed_id"] for p in promises] == [oid]
        for result in (assigned, await h.ledger.request("brief", dict(lane=LANE), h.lead),
                       await h.ledger.request("brief", dict(goal=GOAL), h.lead)):
            assert result["promises"] == promises
            assert all(part in result["text"] for part in (oid, "r2", "Overdue", last["next_check_in"]))
        for caller in (old, dict(h.lead, session_generation="expired")):
            with pytest.raises(ValueError):
                await h.ledger.request("brief", dict(lane=LANE), caller)
        with pytest.raises(ValueError):
            await h.ledger.request("brief", dict(lane="unrelated"), h.lead)
        await tick(h)
        assert len(await notices(h)) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("when", [None, "", "soon", "+0m", "-1h", "2001-01-01T00:00Z",
                                  "2090-01-01T00:00", "2090-01-01T00:00-00:00"])
def test_open_requires_an_unambiguous_future_instant(tmp_path, monkeypatch, when):
    monkeypatch.setenv(SWITCH, "1")

    async def body(h):
        await start(h)
        with pytest.raises(ValueError, match="assistant_owed_due_invalid"):
            await post(h, "undated", "I will send the link when it ships.", owes="Build link", owes_due=when)
        assert await pending(h) == []
        assert await h.answers() == []
        refusal, = [row for row in await all_notices(h) if row["kind"] == "thread_promise_refusal"]
        assert "when it ships" not in refusal["body"]

    run(tmp_path, body)


def test_shipment_requires_a_fresh_post_with_the_exact_build_and_report(tmp_path, monkeypatch):
    import json

    from assistant_owed import instant
    from test_assistant_owed_links import GUIDE, index, observe
    from test_assistant_owed import auth

    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv("PENTACLE_ASSISTANT_WORK_LINKS_ENABLED", "1")

    async def body(h):
        clock = await start(h)
        await index(h)
        await observe(h, GUIDE, "completed")
        first = await post(h, "promise", "I will send build A when it ships.", owes="Build A", owes_due="+1h",
                           owes_shipped=[GUIDE], owes_candidates={GUIDE: "build-A"})
        oid = first["owed_id"]

        def deployments(conn):
            with conn:
                opening = conn.execute("SELECT created_at FROM v2_assistant_owed_links WHERE owed_id=?",
                                       (oid,)).fetchone()[0]
                at = instant(opening).timestamp()
                for index, (report, build) in enumerate((("report-1", "build-A"), ("report-2", "build-A"),
                                                         ("report-3", "build-B")), 1):
                    entry = dict(spec_id=GUIDE, outcome="deployed", candidate=build, installed=[report + "-proof"])
                    conn.execute("INSERT INTO v2_release_outcomes VALUES(?,?,?,?,?,?,?)",
                                 (report, GUIDE, "worker", "generation", "deployed", json.dumps(entry), at + index * 0.000001))

        await h.store.submit(deployments)
        earlier = await post(h, "earlier", "I saw a deployment report.")
        for retry in range(2):
            with pytest.raises(ValueError, match="thread_promise_direct_required"):
                await owed(h, "close", owed_id=oid, delivered_by=earlier["publication_key"])

        def withdraw(conn):
            with conn:
                at = conn.execute("""SELECT created_at FROM v2_assistant_composite_publications
                    WHERE publication_key=?""", (earlier["publication_key"],)).fetchone()[0]
                conn.execute("INSERT INTO v2_release_outcomes VALUES(?,?,?,?,?,?,?)", (
                    "withdrawal", GUIDE, "worker", "generation", "withdrawn",
                    json.dumps(dict(withdraws="report-2")), instant(at).timestamp() + 0.000001))

        await h.store.submit(withdraw)
        with pytest.raises(ValueError, match="thread_promise_direct_required"):
            await owed(h, "close", owed_id=oid, delivered_by=earlier["publication_key"])
        assert len([n for n in await all_notices(h) if n["kind"] == "thread_promise_refusal"]) == 1
        closing = dict(closes=[oid], expected_revision=1)
        for report in (None, "report-2", "report-3", "missing-report"):
            extra = {} if report is None else {"shipment_reports": {GUIDE: report}}
            with pytest.raises(ValueError, match="assistant_owed_work_unmet"):
                await post(h, "new-result", "Build A is installed.", **closing, **extra)
        different = await opened(h, "Other conversation")
        second = await seat(h, NEXT)
        await command(h, "lead.set", different, stream=NEXT, caller=auth(h))
        with pytest.raises(ValueError, match="thread_promise_unavailable"):
            await command(h, "post", different, caller=second, key="wrong-conversation", message="Build A is installed.",
                          **closing, shipment_reports={GUIDE: "report-1"})
        # The promise is public. The ordinary update has no Home parent.
        async def destinations(*home):
            assert [e["daemon_seq"] for e in await h.answers()] == [p["event_id"] for p in home]
            local, = await h.store.submit(lambda c: c.execute(
                "SELECT event_id, event_json FROM session_event_tail WHERE stream_id=?",
                ("thread:" + h.thread,)).fetchall())
            assert local["event_id"] == earlier["event_id"]
            assert json.loads(local["event_json"])["text"] == "I saw a deployment report."

        await destinations(first)
        assert (await pending(h))[0]["owed_id"] == oid

        finish = dict(closing, shipment_reports={GUIDE: "report-1"})
        result = await post(h, "new-result", "Build A is installed.", **finish)
        assert result["closed_owed_ids"] == [oid]
        replay = await post(h, "new-result", "Build A is installed.", **finish)
        assert replay["duplicate"] and replay["event_id"] == result["event_id"]
        stored = await h.store.submit(lambda conn: conn.execute(
            "SELECT evidence FROM v2_promise_actions WHERE publication_key=?", (result["publication_key"],)).fetchone()[0])
        proof, = json.loads(stored)["delivery"]
        assert proof["deployment"]["report_id"] == "report-1"
        assert not await pending(h)
        await destinations(first, result)
        clock.at(first["next_check_in"])
        await tick(h)
        assert await notices(h) == []

    run(tmp_path, body)


@pytest.mark.asyncio
async def test_cli_posts_and_replays_the_same_check_in_receipt(tmp_path, monkeypatch):
    from test_thread_post_wire import daemon, cli

    monkeypatch.setenv(SWITCH, "1")
    async with daemon(tmp_path) as h:
        await mode(h, "reply")
        first_args = ("--owes", "Send link", "--owes-due", "+2h")
        await cli(h, h.source, h.token, "promise", extra=("--owes", "Send link"), error="assistant_owed_due_invalid")
        first = await cli(h, h.source, h.token, "promise", extra=first_args)
        exact = await cli(h, h.source, h.token, "promise", extra=first_args)
        assert exact["duplicate"] and exact["event_id"] == first["event_id"]
        assert exact["owed_id"] == first["owed_id"] and exact["next_check_in"] == first["next_check_in"]
        assert first["next_check_in"].endswith("Z") and first["revision"] == 1
        oid = first["owed_id"]
        delay = ("--updates", oid, "--expected-revision", "1", "--owes-due", "+3h")
        changed = await cli(h, h.source, h.token, "delay", extra=delay)
        assert changed["revision"] == 2 and changed["next_check_in"] > first["next_check_in"]
        final = ("--closes", oid, "--expected-revision", "2")
        closed = await cli(h, h.source, h.token, "final", extra=final)
        assert closed["closed_owed_ids"] == [oid]
        assert (await cli(h, h.source, h.token, "final", extra=final))["event_id"] == closed["event_id"]
