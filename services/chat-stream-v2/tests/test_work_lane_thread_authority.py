"""Accountable threads through the authenticated lane and thread operations."""
import pytest

from test_assistant_owed import ASSISTANT
from test_thread_brief import OPERATOR
from test_thread_publish_tags import run
from test_thread_registry import command, configure, opened
from test_work_lanes import Env, seed_legacy_done, seed_lane_work, seed_pending_goal, seed_routed_lane_input
from test_work_lanes_adoption import _admit_routing_lane
from thread_items import items

SETTING = "thread.lane.ownership"


async def snapshot(store):
    tables = ("v2_assistant_composite_lanes", "v2_work_lane_events", "v2_work_index_state",
              "v2_assistant_composite_publications", "v2_work_lane_updates")
    return await store.read(lambda conn: [conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                                          for table in tables])


async def mode(h, value):
    return await h.ledger.request("setting.set", {"name": SETTING, "value": value}, OPERATOR)


async def bind(env, lane, identity, *, request_id="bind-thread", **kwargs):
    return await env.op("bind_thread", {"accountable_thread_id": identity}, lane=lane["lane_id"],
                        version=lane["version"], request_id=request_id, **kwargs)


@pytest.mark.parametrize("journey", ["fresh", "promotion", "reopen"])
def test_old_admission_is_refused_after_cutover_and_can_be_retried(tmp_path, journey):
    async def body(h):
        env = Env(h.store, h.composite, h.generation)
        await configure(h)
        identity = await opened(h, "Assigned work")
        other = await opened(h, "Different assignment")
        if journey == "promotion":
            await _admit_routing_lane(env, "lane-existing", "Promote this", "routing-message")
            target = "lane-existing"
            version = (await h.store.get_assistant_composite_lane(stream_id=ASSISTANT, lane_id=target))["version"]
        if journey == "reopen":
            old = (await env.adopt("stream:reopen", state="paused", lead=False))["lane"]
            old = await seed_legacy_done(env, old)
        await mode(h, "on")
        if journey != "reopen":
            target = target if journey == "promotion" else await h.store.lane_id_for("stream:new", ASSISTANT)
            await seed_pending_goal(h.store, "epic_fixture_owner", target)

        async def apply(**owner):
            if journey == "reopen":
                return await env.op("set_state", {"to": "paused", "parked": True, "reason": "Reopen", **owner},
                                    lane=old["lane_id"], version=old["version"], request_id="reopen")
            promotion = {"lane_id": target} if journey == "promotion" else {}
            return await env.op("adopt", {"adoption_key": "stream:new", "title": "New work", "work_state": "paused",
                                         "visible_chat": {"stream_id": ASSISTANT}, "emit_started": True,
                                         "goals": ["epic_fixture_owner"], **promotion, **owner},
                                lane=target if journey == "promotion" else None,
                                version=version if journey == "promotion" else None, request_id="adopt")

        before = await snapshot(h.store)
        with pytest.raises(ValueError, match="^work_lane_accountable_thread_required$"):
            await apply()
        assert await snapshot(h.store) == before
        result = await apply(accountable_thread_id=identity)
        assert result["lane"]["accountable_thread_id"] == identity
        assert result["lane"]["executor"] is None
        assert result["event"]["payload"]["accountable_thread_id"] == identity
        after = await snapshot(h.store)
        assert (await apply(accountable_thread_id=identity))["duplicate"]
        with pytest.raises(ValueError, match="^work_lane_idempotency_conflict$"):
            await apply(accountable_thread_id=other)
        assert await snapshot(h.store) == after
    run(tmp_path, body)


def test_binding_census_authorization_version_and_duplicates(tmp_path):
    from test_assistant_owed import auth

    async def body(h):
        env = Env(h.store, h.composite, h.generation)
        await configure(h)
        thread = await opened(h, "The accountable thread")
        private = await opened(h, "Private source")

        def source_boundaries(conn):
            from thread_registry import request
            with conn:
                conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                             (private, "private-key", "operator:other", "private-intent", "{}"))
                return request(conn, "other:assistant", "thread.open", {"title": "Different composite"},
                               "operator:fixture", None)["thread_id"]
        external = await h.store.submit(source_boundaries)
        first = (await env.adopt("stream:first", state="paused", lead=False))["lane"]
        second = (await env.adopt("stream:second", state="paused", lead=False))["lane"]
        await mode(h, "prepare")
        before = await snapshot(h.store)
        with pytest.raises(ValueError, match="^thread_ledger_unauthorized$"):
            await h.ledger.request("setting.set", {"name": SETTING, "value": "on"}, auth(h))
        with pytest.raises(ValueError, match="^work_lane_accountable_thread_required"):
            await mode(h, "on")
        with pytest.raises(ValueError, match="^assistant_lane_version_conflict$"):
            await bind(env, {**first, "version": first["version"] - 1}, thread)
        with pytest.raises(ValueError, match="^assistant_actor_generation_unverified$"):
            await bind(env, first, thread, gen="previous-generation")
        for inaccessible in (private, external):
            with pytest.raises(ValueError, match="^work_lane_accountable_thread_invalid$"):
                await bind(env, first, inaccessible)
        assert await snapshot(h.store) == before
        bound = (await bind(env, first, thread))["lane"]
        assert (bound["lane_id"], bound["work_state"], bound["owner_kind"], bound["members"]) == (
            first["lane_id"], first["work_state"], first["owner_kind"], first["members"])
        before = await snapshot(h.store)
        with pytest.raises(ValueError, match="^work_lane_accountable_thread_conflict$"):
            await bind(env, second, thread, request_id="same-owner")
        assert await snapshot(h.store) == before
        await bind(env, second, await opened(h, "A different accountable thread"), request_id="distinct-owner")
        await mode(h, "on")
    run(tmp_path, body)


def test_assignment_changes_are_atomic_and_fence_old_dispatches(tmp_path):
    from test_thread_leads import close, seat
    from test_thread_tags import OTHER

    async def body(h):
        env = Env(h.store, h.composite, h.generation)
        await configure(h)
        first = await seat(h, role="lead")
        worker = await seat(h, "fixture-root:worker", role="worker")
        thread = await opened(h, "The work stays here")
        await command(h, "lead.set", thread, stream=OTHER)
        await mode(h, "on")
        lane = (await env.adopt("stream:staffed", state="active", lead=False,
                                accountable_thread_id=thread))["lane"]
        assert lane["executor"] == {"stream_id": OTHER, "generation": first["session_generation"]}
        await seed_routed_lane_input(h.store, lane, (OTHER, first["session_generation"]))
        route = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity="earlier-turn")

        async def authorize(generation):
            return await h.store.authorize_assistant_composite_dispatch(
                stream_id=ASSISTANT, dispatch_id=route["dispatch_id"], actor=OTHER, generation=generation)

        assert (await authorize(first["session_generation"]))["dispatch_id"] == route["dispatch_id"]
        with pytest.raises(ValueError, match="^work_lane_lead_ineligible$"):
            await command(h, "lead.set", thread, stream=worker["stream_id"])
        with pytest.raises(ValueError, match="^work_lane_accountable_lead_conflict$"):
            await env.op("set_lead", {"lead": None}, lane=lane["lane_id"], version=lane["version"])
        assert (await h.store.get_work_lane(lane["lane_id"]))["lane"] == lane
        await command(h, "lead.clear", thread)
        stored = (await h.store.get_work_lane(lane["lane_id"]))["lane"]
        assert stored["accountable_thread_id"] == thread and stored["executor"] is None
        assert stored["bound_stream_id"] is None and stored["version"] == lane["version"] + 1
        await command(h, "lead.set", thread, stream=OTHER)
        with pytest.raises(ValueError, match="^assistant_dispatch_assignment_unverified$"):
            await authorize(first["session_generation"])
        await close(h, first)
        assert (await h.store.get_work_lane(lane["lane_id"]))["lane"]["executor"] is None
        current = await seat(h, role="nexus")
        await command(h, "lead.set", thread, stream=OTHER)
        stored = (await h.store.get_work_lane(lane["lane_id"]))["lane"]
        assert stored["accountable_thread_id"] == thread
        assert stored["executor"] == {"stream_id": OTHER, "generation": current["session_generation"]}
        with pytest.raises(ValueError, match="^assistant_actor_generation_unverified$"):
            await authorize(first["session_generation"])
        successor = await seat(h, "fixture-root:successor", role="lead")
        await h.store.work_lane_handoff(OTHER, successor["stream_id"], check_only=True)
        moved, = await h.store.work_lane_handoff(OTHER, successor["stream_id"])
        assert moved["lane_id"] == lane["lane_id"]
        shown = (await h.store.get_work_lane(lane["lane_id"]))["lane"]
        thread_view = await command(h, "show", thread)
        assert shown["executor"] == thread_view["lead"]
        assert shown["executor"] == {"stream_id": successor["stream_id"], "generation": successor["session_generation"]}
        assert shown["accountable_thread_id"] == thread
    run(tmp_path, body)


def test_bound_lane_passes_to_the_desk_even_with_writes_disabled(tmp_path):
    async def body(h):
        env = Env(h.store, h.composite, h.generation)
        await configure(h)
        identity = await opened(h, "Keep this accountable source")
        lane = (await env.adopt("stream:legacy", state="paused", lead=False))["lane"]
        await mode(h, "prepare")
        result = await bind(env, lane, identity)
        assert result["lane"]["accountable_thread_id"] == identity
        assert result["event"]["operation"] == "bind_thread"
        assert (await bind(env, lane, identity))["duplicate"]
        await mode(h, "off")
        assert (await command(h, "finish", identity))["state"] == "finished"
        # The owner can finish a manual opening, but the desk must also review its missing opening proof.
        duties = await items(h)
        assert duties.keys() == {"lane", "review"}
        assert duties["review"]["source_id"] == identity + ":review:" + identity
        assert "opening proof" in duties["review"]["label"]
        assert "accountable_thread_id" not in (await h.store.get_work_lane(lane["lane_id"]))["lane"]
    run(tmp_path, body)


def test_owner_and_members_survive_completion_and_restart(tmp_path):
    import asyncio

    from store import Store
    from test_thread_lifecycle import decision

    saved = {}

    async def body(h):
        env = Env(h.store, h.composite, h.generation)
        h.store.lane_presence_reader = lambda: []
        await configure(h)
        thread = await opened(h, "Accountable destination")
        source = await opened(h, "Unrelated source")
        unrelated = await opened(h, "Unrelated destination")
        await mode(h, "on")
        lane = (await env.adopt("stream:retain", state="blocked", blocker="Wait on fixture", lead=False,
                                accountable_thread_id=thread))["lane"]
        with pytest.raises(ValueError, match="^thread_accountable_lane_open$"):
            await decision(h, "retire", thread, "retire")
        with pytest.raises(ValueError, match="^thread_accountable_lane_open$"):
            await command(h, "merge.preview", thread, survivor_id=unrelated)
        target = await command(h, "show", thread)
        await decision(h, "merge", source, "merge-into-lane", survivor_id=thread,
                       expected_survivor_revision=target["revision"])
        assert (await command(h, "show", source))["canonical_thread_id"] == thread
        await seed_lane_work(h.store, lane["lane_id"])
        members = (await h.store.get_work_lane(lane["lane_id"]))["lane"]["members"]
        done = await env.op("set_state", {"to": "done", "reason": "Work finished", "outcome": "Verified result"},
                            lane=lane["lane_id"], version=lane["version"])
        saved.update(done["lane"])
        assert saved["accountable_thread_id"] == thread
        assert saved["members"] == members
        await decision(h, "finish", thread, "finish-thread", evidence="local evidence")
        with pytest.raises(ValueError, match="^work_lane_accountable_thread_invalid$"):
            await env.op("set_state", {"to": "paused", "parked": True, "reason": "Reopen"},
                         lane=lane["lane_id"], version=saved["version"])
    run(tmp_path, body)

    async def after_restart():
        store = Store(str(tmp_path / "store.db"))
        store.start()
        try:
            shown = await store.get_work_lane(saved["lane_id"])
            assert shown["lane"] == saved
            assert [event["payload"].get("accountable_thread_id") for event in shown["events"]
                    if event["operation"] == "adopt"] == [saved["accountable_thread_id"]]
        finally:
            store.stop()
    asyncio.run(after_restart())


@pytest.mark.usefixtures("virtual_submission_clock")
def test_vacancy_wakes_desk_independently_of_requests_and_rechecks_replacement(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, SENDER, _run
    from test_thread_record import APPEND, enable, opened as open_public, rpc
    import test_send_semantics
    from store import Store
    from test_thread_overlap import restart
    from test_outbound_notices import _DelayedUserProof
    from test_thread_work_notice import drain, notices
    from store_lifecycle_authority import front_desk_spec
    from thread_tags import FILING
    from thread_reply_duty import return_due
    from work_lanes_projection import WorkLanesInventory

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "ledger.db")))

    async def body(h):
        h.store.lifecycle_front_desk = front_desk_spec(h.composite)
        h.ledger = h.server.thread_ledger
        await h.ledger.initialize()
        h.composite.thread_ledger = h.ledger
        await configure(h)
        await h.ledger.request("setting.set", {"name": FILING, "value": "on"}, OPERATOR)
        for sid in (SEAT_B, SENDER):
            await h.store.update_session(*sid.split(":", 1), role="lead")
        async def apply(operation, payload, **scope):
            return await h.composite.operation({
                "type": "assistant.operation", "request_id": operation, "composite_stream_id": COMPOSITE_CHAT,
                "operation": "work_lane." + operation, "payload": payload, **scope,
                "_auth_context": {"stream_id": SEAT_A, "token_verified": True, "session_generation": h.gen[SEAT_A]},
            }, actor_stream_id=SEAT_A)

        await mode(h, "on")
        thread = await open_public(h)
        lane_id = await h.store.lane_id_for("stream:vacant", COMPOSITE_CHAT)
        await seed_pending_goal(h.store, "epic_fixture_vacancy", lane_id)
        reply = await apply("adopt", {"adoption_key": "stream:vacant", "title": "Vacant work", "icon": "cube",
            "accountable_thread_id": thread, "visible_chat": {"stream_id": COMPOSITE_CHAT},
            "work_state": "paused", "goals": ["epic_fixture_vacancy"]})
        assert reply["lane"]["executor"] is None
        h.server.work_lanes = WorkLanesInventory(h.store, h.sessions, h.server.broadcast)
        frame = {"lane_id": lane_id, "_auth_context": OPERATOR}
        detail = await h.server._on_work_lanes_show(frame)
        assert detail["projection"]["accountable_thread_id"] == thread
        assert detail["projection"]["executor"] is None
        with pytest.raises(VerbError, match="work lanes require"):
            await h.server._on_work_lanes_show({**frame, "_auth_context": {}})

        def vacancies_heard():
            return sum(name == SEAT_A.split(":")[1] and "lane-vacancy" in text for name, text in h.tmux.inputs)

        async def scan():
            await return_due(h.composite)
            await return_due(h.composite)
            # The thread itself has its own task, see test_thread_task.py.
            return [row for row in await notices(h) if "lane-vacancy" in row["notice_id"]]

        first, = await scan()
        assert first["recipient_stream_id"] == SEAT_A
        assert lane_id in first["body"]
        await command(h, "lead.set", thread, stream=SEAT_B)
        inventory = await h.server._on_work_lanes_list({"_auth_context": OPERATOR})
        shown = next(lane for lane in inventory["lanes"] if lane["lane_id"] == lane_id)
        assert shown["executor"] == {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
        await drain(h)
        assert vacancies_heard() == 0
        first, = await scan()
        assert first["terminal_reason"] == "thread_work_superseded"

        await h.store.mark_closed(*SEAT_B.split(":", 1), closed_at="2026-12-21T04:00:00Z",
                                  pane_status="pane_dead", expected_generation=h.gen[SEAT_B])
        await enable(h)
        for key in ("pending-one", "pending-two"):
            await rpc(h, APPEND, thread_id=thread, request_id=key, input="Request kept on the thread")
        # Multiple pending requests and the lane must share a single incident.
        first, lost = await scan()
        assert lost["notice_id"] != first["notice_id"] and not lost["terminal_at"]
        def settle(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_routes SET answered_by_event_id=123 "
                             "WHERE input_request_id IN ('pending-one','pending-two')")
        await h.store.submit(settle)
        await drain(h)
        await scan()
        await drain(h)
        assert vacancies_heard() == 1
        await command(h, "lead.clear", thread)
        assert len(await scan()) == 2
        await command(h, "lead.set", thread, stream=SENDER)
        await command(h, "lead.clear", thread)
        assert len(await scan()) == 3

        await command(h, "lead.set", thread, stream=SENDER)
        for expected in (4, 5):
            await h.store.update_session(*SENDER.split(":", 1), offline_since_ts="2026-01-01T00:00:00Z")
            assert len(await scan()) == expected
            proof = h.comms.submission_proof = _DelayedUserProof()
            await drain(h)
            proof.landed = True
            await drain(h)
            assert vacancies_heard() == expected - 2
            await h.store.update_session(*SENDER.split(":", 1), offline_since_ts=None)
            assert (await h.server._on_work_lanes_show(frame))["projection"]["executor"]["generation"] == h.gen[SENDER]
            assert len(await scan()) == expected
            h.composite.thread_ledger, _ = await restart(h, h.ledger)
        losses = (await scan())[-2:]
        assert losses[0]["notice_id"] != losses[1]["notice_id"]
        assert all(row["delivered_at"] for row in losses)

        # The delivery fence observes recovery before the next vacancy sweep.
        await h.store.update_session(*SENDER.split(":", 1), offline_since_ts="2026-01-01T00:00:00Z")
        third = (await scan())[-1]
        await h.store.update_session(*SENDER.split(":", 1), offline_since_ts=None)
        await drain(h)
        stale = (await notices(h))[-1]
        assert stale["notice_id"] == third["notice_id"]
        assert stale["terminal_reason"] == "thread_work_superseded"
        assert vacancies_heard() == 3
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await h.store.update_session(*SENDER.split(":", 1), offline_since_ts="2026-01-01T00:00:00Z")
        current = await scan()
        assert len(current) == 7, "The loss after a recovery observed at the input fence needs its own alert"
        assert current[-1]["notice_id"] != third["notice_id"]
        await drain(h)
        await drain(h)
        assert vacancies_heard() == 4
        assert len(await scan()) == 7

        # The staffed sweep wins between the stale refusal and terminal write.
        # The late cancellation must not advance the next incident too.
        await h.store.update_session(*SENDER.split(":", 1), offline_since_ts=None)
        await scan()
        await h.store.update_session(*SENDER.split(":", 1), offline_since_ts="2026-01-01T00:00:00Z")
        racing = (await scan())[-1]
        await h.store.update_session(*SENDER.split(":", 1), offline_since_ts=None)
        terminal = h.store.terminal_outbound_notice
        observed = []

        async def sweep_first(notice_id, **kwargs):
            assert notice_id == racing["notice_id"]
            await scan()
            observed.append(notice_id)
            return await terminal(notice_id, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(h.store, "terminal_outbound_notice", sweep_first)
            await drain(h)
        assert observed == [racing["notice_id"]] and vacancies_heard() == 4
        await h.store.update_session(*SENDER.split(":", 1), offline_since_ts="2026-01-01T00:00:00Z")
        final = await scan()
        assert len(final) == 9
        prefix, number = racing["notice_id"].rsplit(":", 1)
        assert final[-1]["notice_id"] == f"{prefix}:{int(number) + 1}"

        # Only a typed cancellation of this still-current undelivered alert counts.
        def controls(conn):
            import json
            import thread_work_notice as work
            notice = final[-1]
            prepared = json.dumps(dict(json.loads(notice["metadata"]), thread_work_prepared=1))
            with conn:
                work.record_stop(conn, notice, work.MISSING)
                work.record_stop(conn, dict(notice, delivered_at="sent"), work.STALE)
                work.record_stop(conn, dict(notice, metadata=prepared), work.STALE)
                work.record_stop(conn, dict(notice, notice_id=work.HELP + "unrelated"), work.STALE)
                work.record_stop(conn, first, work.STALE)  # Old assignment.
        await h.store.submit(controls)
        assert len(await scan()) == 9
    _run(tmp_path, body, front_desk=True)
