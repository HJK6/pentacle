"""Guarded starts across the session journal's host-transfer commit."""
import asyncio
from contextlib import asynccontextmanager

import pytest

import question_guard as qg
import question_guard_support as guards
import store_host_transfer as journal
from sessions import VerbError
from spawnctl import SpawnCtl
from test_host_transfer_authority import NEW, OLD, SPEC, claim_bundle, fixture, prepare_bundle
from test_lifecycle_continuity import Panes
from test_question_contract_d3 import _ask
from test_window_schedule_contract import RouteProbeSpecs
from work_lane_link import link_specs


class CountingPanes(Panes):
    def __init__(self):
        super().__init__()
        self.starts = []

    async def new_session(self, name, command, cwd=None, env=None, depends_on=()):
        self.starts.append(name)
        await super().new_session(name, command, cwd, env)


def wire(server, panes, specs):
    ctl = SpawnCtl(server.store, server.sessions, tmux=panes, specs=specs)
    server.spawnctl = ctl
    return guards.wire_guard(server.store, server.notify, ctl)


async def attempt(server, actor, **changes):
    msg = dict(type="spawn", command="run", session_name="guarded", spec_id=SPEC,
               idempotency_key="bound-start", request_id="bound-start", top_level=True,
               objective="Pending dependent action", question_id="pending",
               question_permit_value="yes", _auth_context=guards.relay_auth(*actor))
    msg.update(changes)
    try:
        # Exercise server lineage and SpawnCtl admission independently of lane rulings.
        await server._authorize_spawn_parent(msg)
        reply = await server.spawnctl.spawn(msg, server.local_host)
    except (journal.TransferError, VerbError) as exc:
        return exc.code
    await asyncio.gather(*server.spawnctl._background_spawns)
    return reply["type"]


@asynccontextmanager
async def pending(tmp_path, **changes):
    panes = CountingPanes()
    async with fixture(tmp_path, authority=True, questions=True, tmux=panes) as bundle:
        store, server, composite, gateway, *_ = bundle
        specs = RouteProbeSpecs.rooted(tmp_path, SPEC, guards.SPEC)
        guard = wire(server, panes, specs)
        await link_specs(store, SPEC, guards.SPEC)
        source = OLD, (await store.fetch_session("node-a", "old"))["session_generation"]
        assert (await server.notify.prompt(_ask("pending", producer=OLD)))["type"] == "prompt.ask.ok"
        assert await attempt(server, source, **changes) == "question_pending"
        row, *_ = await claim_bundle(store, server, gateway, composite)
        parts = await prepare_bundle(store, server, row)
        part = next(p for p in parts if p["source"] == OLD)
        successor = part["target"], part["target_generation"]
        yield server, guard, row, source, successor, panes, specs


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["yes", "no"])
@pytest.mark.parametrize("move", [False, True])
async def test_answer_controls_exact_start(tmp_path, choice, move):
    async with pending(tmp_path) as (server, guard, row, source, target, panes, specs):
        store, notify = server.store, server.notify
        wake = await store.register_watch_wake("wake", *source, dict(
            request_id="wake", due_at=200, note="check pending action", urgent=False), now=100)
        if move:
            assert (await server.host_transfer.commit(row))["state"] == "committed"
            assert await attempt(server, source) == "authority_retired"
            owner = target
        else:
            auth = guards.relay_auth(*source)
            result = await server.host_transfer.mutate(lambda c: journal.cancel(c, row["command_id"], auth))
            assert result["state"] == "cancelled"
            owner = source
        await notify.project_host_transfer()
        question = await notify._db.call("get_agent_question", "pending")
        assert (question["producer_stream_id"], question["producer_session_generation"]) == owner
        assert any(w["id"] == wake["id"] and w["state"] == "active"
                   for w in await store.list_watch_wake("wake", *owner))
        before = await attempt(server, owner)
        assert panes.starts == []
        answer = await guards.card_answer(notify, question, choice)
        assert answer["type"] == "notification.resolve.ok"
        resolved = await notify._db.call("get_agent_question", "pending")
        assert resolved["state"] == "answered" and resolved["answer"]["selections"] == [choice]
        after = await attempt(server, owner)
        expected = "spawn.ok" if choice == "yes" else "question_denied"
        starts = ["guarded"] if choice == "yes" else []
        observed = before, after, panes.starts
        assert observed == ("question_pending", expected, starts), observed
        assert await attempt(server, owner) == expected
        assert panes.starts == starts

    # Reopen both databases with fresh controller, session cache and guard.
    async with restarted(tmp_path, panes, specs) as server:
        await server.notify.project_host_transfer()
        assert await attempt(server, owner) == expected
        if move:
            assert await attempt(server, source) == "authority_retired"
        assert panes.starts == starts


@asynccontextmanager
async def restarted(tmp_path, panes, specs):
    from main import assemble_server, assemble_sessions
    from notify import Notify
    from store import Store

    store = Store(str(tmp_path / "sessions.db"))
    store.start()
    try:
        sessions = assemble_sessions(store, tmux=panes, local_host="node-a")
        await sessions.refresh()
        server = assemble_server(store=store, sessions=sessions, local_host="node-a")
        server.notify = Notify(str(tmp_path / "notifications.db"), sessions=sessions)
        try:
            wire(server, panes, specs)
            await server.notify.start()
            yield server
        finally:
            await server.close()
            await server.notify.stop()
    finally:
        store.stop()


async def binding(guard, qid="pending"):
    (_, result), = await guard.bindings_for(qid)
    return result


def assert_moved(before, after, target):
    origin = before["owner_stream_id"], before["owner_generation"]
    *history, move = after["transfers"]
    assert history == before["transfers"]
    assert (move["from"], move["from_generation"], move["to"]) == (*origin, target[0])
    assert move["at"]
    assert after == dict(before, owner_stream_id=target[0], owner_generation=target[1],
                         owner_epoch=before["owner_epoch"] + 1, transfers=after["transfers"])


@pytest.mark.asyncio
async def test_retired_request_paused_before_actor_lock_and_changed_retries(tmp_path, monkeypatch):
    async with pending(tmp_path) as (server, guard, row, source, target, panes, _):
        before = await binding(guard)
        reached, resume = asyncio.Event(), asyncio.Event()
        lock = server.sessions.actor_effect_lock

        @asynccontextmanager
        async def paused(actor):
            if actor == source:
                reached.set()
                await resume.wait()
            async with lock(actor):
                yield

        monkeypatch.setattr(server.sessions, "actor_effect_lock", paused)
        stale = asyncio.create_task(attempt(server, source))
        try:
            await asyncio.wait_for(reached.wait(), 3)
            await server.host_transfer.commit(row)
            assert_moved(before, await binding(guard), target)
            question = await guards.question_state(server.notify, "pending")
            assert question["producer_stream_id"] == OLD  # still in the projection gap
            assert (await guards.card_answer(server.notify, question, "yes"))["type"] == "notification.resolve.ok"
        finally:
            resume.set()
            await asyncio.gather(stale, return_exceptions=True)
        assert stale.result() == "authority_retired"
        assert await attempt(server, (target[0], "wrong-generation")) == "actor_generation_changed"
        other = await server.store.fetch_session("node-b", "new")
        assert await attempt(server, (NEW, other["session_generation"])) == "question_guard_conflict"
        for change in ({"question_permit_value": "no"}, {"question_confirm_token": "changed"},
                       {"objective": "Changed request"}, {"command": "different"}, {"top_level": False}):
            assert await attempt(server, target, **change) == "question_guard_conflict"
        assert panes.starts == []
        assert await attempt(server, target) == "spawn.ok"
        assert panes.starts == ["guarded"]


@pytest.mark.asyncio
async def test_default_parent_cannot_change_with_the_caller(tmp_path):
    async with pending(tmp_path, top_level=False) as (server, guard, row, source, target, panes, _):
        assert (await binding(guard))["action"]["parent_stream_id"] == source[0]
        await server.host_transfer.commit(row)
        question = await guards.question_state(server.notify, "pending")
        assert (await guards.card_answer(server.notify, question, "yes"))["type"] == "notification.resolve.ok"
        assert await attempt(server, target, top_level=False) == "question_guard_conflict"
        assert panes.starts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("copy_first", [True, False])
async def test_decision_racing_commit(tmp_path, copy_first, monkeypatch):
    from test_schedule_transport import _answer_without_copy

    async with pending(tmp_path) as (server, guard, row, source, target, panes, _):
        question = await guards.question_state(server.notify, "pending")
        await _answer_without_copy(server, question, "yes")
        write = guard._write_decision
        reached, resume = asyncio.Event(), asyncio.Event()
        writes = []

        async def intercepted(key, decision):
            if not copy_first:
                reached.set()
                await resume.wait()
            ok = await write(key, decision)
            writes.append((decision["owner_stream_id"], decision["owner_epoch"], ok))
            return ok

        monkeypatch.setattr(guard, "_write_decision", intercepted)
        if copy_first:
            assert await guard.reconcile_pending() == 1
            original = await binding(guard)
            await server.host_transfer.commit(row)
            assert await binding(guard) == original
            assert writes == [(source[0], 1, True)]
            assert await attempt(server, target) == "question_guard_conflict"
            assert await attempt(server, source) == "authority_retired"
            assert panes.starts == []
        else:
            poll = asyncio.create_task(guard.reconcile_pending())
            try:
                await asyncio.wait_for(reached.wait(), 3)
                await server.host_transfer.commit(row)
            finally:
                resume.set()
                await asyncio.gather(poll, return_exceptions=True)
            assert poll.result() == 1
            assert writes == [(source[0], 1, False), (target[0], 2, True)]
            assert await attempt(server, target) == "spawn.ok"
            assert panes.starts == ["guarded"]
        assert await guard.reconcile_pending() == 0


async def change_row(server, sql, args):
    assert await server.host_transfer.mutate(lambda c: c.execute(sql, args).rowcount) == 1


async def schedule(server, guard, actor, qid, **fields):
    """Insert a real guarded one-shot and its generation-bearing receipt."""
    sessions = guards.FakeSessions()
    sessions.rows[actor[0]] = dict(sessions.rows[guards.OWNER], stream_id=actor[0],
                                   session_generation=actor[1])
    scheduler = guards.WindowSchedule(server.store, sessions, guards.FakeComms(),
                                      guards.FakeSpawn(), local_host="node-a")
    scheduler.question_guard = guard
    scheduler.mark_store_ready()
    reply = await guards.insert_schedule(scheduler, qid, question_permit_value="approve",
                                         from_stream_id=actor[0], _auth_context=guards.relay_auth(*actor), **fields)
    assert reply["type"] == "schedule.insert.ok"
    return reply["schedule"]["schedule_id"]


async def permit_schedule(server, owner, digest):
    text = "Please proceed with the requested build."
    message = await guards.seed_operator_message(server.store, text, to_stream_id=owner[0])
    actor = dict(stream_id=owner[0], generation=owner[1])
    answer = await guards.relay_answer(server.notify, "scheduled", text=text, source=message, **actor)
    assert answer["type"] == "prompt.answer.ok", answer
    permit = await guards.disposition(server.notify, "scheduled", source=message, action_sha256=digest,
                                      decision="permit", **actor)
    assert permit["type"] == "prompt.disposition.ok", permit


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["parent", "handoff_source", "verb", "actor_kind", "unchanged"])
async def test_schedule_transfer_dispatch(tmp_path, monkeypatch, request, case):
    async with pending(tmp_path) as (server, guard, row, source, target, panes, _):
        store, notify, ctl = server.store, server.notify, server.spawnctl
        await guards.seed_question(notify, question_id="scheduled", producer=source[0], generation=source[1])
        fields = {"parent_stream_id": source[0]} if case == "parent" else {}
        if case == "handoff_source":
            fields["handoff_from_stream_id"] = source[0]
        sid = await schedule(server, guard, source, "scheduled", target_host="node-a", **fields)
        original = await guards.schedule_row(store, sid)
        if case in ("verb", "actor_kind"):
            value = "schedule.run" if case == "verb" else "service"
            await change_row(server,
                f"UPDATE v2_operation_receipts SET {case}=? WHERE request_id=? AND phase='row_committed'",
                (value, original["request_id"]))

        scheduler = guards.WindowSchedule(store, server.sessions, guards.FakeComms(), ctl, local_host="node-a")
        scheduler.question_guard = guard
        scheduler.mark_store_ready()
        dispatches = []
        spawn = ctl.spawn

        async def observe(msg, host):
            auth = msg["_auth_context"]
            dispatches.append((auth["stream_id"], auth["session_generation"]))
            return await spawn(msg, host)

        async def inert_launch(msg, host, name):
            return "run", {}, {}

        monkeypatch.setattr(ctl, "spawn", observe)
        monkeypatch.setattr(ctl, "_resolve_launch", inert_launch)
        receipt = await scheduler._get_receipt(original["request_id"], "row_committed")
        before = await binding(guard, "scheduled")
        direct = await binding(guard)
        prepared = await server.host_transfer.read(row["command_id"])
        refused = None
        try:
            await server.host_transfer.commit(row)
        except journal.TransferError as exc:
            refused = exc.code
        await notify.project_host_transfer()
        if refused is not None:
            assert await server.host_transfer.read(row["command_id"]) == prepared
            assert await guards.schedule_row(store, sid) == original
            assert await scheduler._get_receipt(original["request_id"], "row_committed") == receipt
            assert await binding(guard, "scheduled") == before
            assert await binding(guard) == direct
            assert await store.transfer_authority_state(*source) is None
            assert await store.transfer_authority_state(*target) == "prepared"
            question = await guards.question_state(notify, "scheduled")
            assert (question["producer_stream_id"], question["producer_session_generation"]) == source
        else:
            # Exercise actual dispatch even if an invalid move was accepted.
            assert_moved(before, await binding(guard, "scheduled"), target)
            await permit_schedule(server, target, before["action_sha256"])

        result = await scheduler._fire_schedule(sid)
        await asyncio.gather(*ctl._background_spawns)
        child = await store.fetch_session("node-a", panes.starts[0]) if panes.starts else None
        observed = dict(refused=refused, dispatches=len(dispatches), starts=len(panes.starts),
                        successor_generation=dispatches == [target], result=result["type"],
                        generation_missing=bool(dispatches and dispatches[0][1] is None),
                        rollback_verified=refused is not None,
                        approved_parent=before["action"].get("parent_stream_id"),
                        actual_parent=child and child["parent_stream_id"],
                        approved_handoff=before["action"].get("handoff_from_stream_id"),
                        actual_handoff=child and child["handoff_from_stream_id"])
        request.node.user_properties.extend(observed.items())
        if case == "unchanged":
            assert refused is None and result["type"] == "schedule.run.ok", result
            with pytest.raises(VerbError) as repeated:
                await scheduler._fire_schedule(sid)
            assert repeated.value.code == "invalid_transition"
            assert dispatches == [target] and len(panes.starts) == 1
            assert child and child["parent_stream_id"] == before["action"].get("parent_stream_id")
            assert await guards.dispatch_count(store, sid) == 1
        else:
            assert refused == "transfer_schedule_custody_unknown", observed
            assert result["type"] == "schedule.run.deferred"
            assert result["error_code"] == "question_pending"
            assert dispatches == panes.starts == []
            assert await guards.dispatch_count(store, sid) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "retry_pending"])
async def test_late_schedule_moves_only_with_its_own_row_once(tmp_path, monkeypatch, state):
    async with pending(tmp_path) as (server, guard, row, source, target, _, _):
        store, notify = server.store, server.notify
        other = NEW, (await store.fetch_session("node-b", "new"))["session_generation"]
        for qid, actor in (("late", source), ("unrelated", other), ("cancelled", source)):
            await guards.seed_question(notify, question_id=qid, producer=actor[0], generation=actor[1])
        unrelated = await schedule(server, guard, other, "unrelated")
        cancelled = await schedule(server, guard, source, "cancelled")
        await change_row(server,
            "UPDATE v2_schedules SET state='cancelled' WHERE schedule_id=?", (cancelled,))
        controls = [(qid, sid, await binding(guard, qid), await guards.schedule_row(store, sid))
                    for qid, sid in (("unrelated", unrelated), ("cancelled", cancelled))]
        call = notify._db.call
        late = []

        async def bind_after_read(method, *args, **kwargs):
            result = await call(method, *args, **kwargs)
            if method == "host_transfer_questions":
                assert notify._host_transfer_lock.locked()
                sid = await schedule(server, guard, source, "late")
                await change_row(server,
                    "UPDATE v2_schedules SET state=? WHERE schedule_id=?", (state, sid))
                late.append((sid, await binding(guard, "late")))
            return result

        monkeypatch.setattr(notify._db, "call", bind_after_read)
        committed = await server.host_transfer.commit(row)
        (sid, original), = late
        current = await guards.schedule_row(store, sid)
        assert (current["owner_stream_id"], current["state"]) == (target[0], state)
        assert current["created_by_stream_id"] == OLD
        assert_moved(original, await binding(guard, "late"), target)
        saved = [await binding(guard, qid) for qid in ("late", "pending")]
        replay = await server.host_transfer.mutate(lambda c: journal.commit(
            c, row["command_id"], server.operator_credential_registry), credential=True)
        assert replay["receipt"] == committed["receipt"]
        for _ in range(2):
            await notify.project_host_transfer()
        assert [await binding(guard, qid) for qid in ("late", "pending")] == saved
        for qid, sid, prior, record in controls:
            assert await binding(guard, qid) == prior
            assert await guards.schedule_row(store, sid) == record


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "rollback", "missing_question", "schedule_generation", "receipt", "receipt_target", "parent_only", "permitted_parent",
])
async def test_failed_commit_keeps_both_bindings_and_schedule(tmp_path, monkeypatch, failure):
    async with pending(tmp_path) as (server, guard, row, source, target, panes, _):
        store, notify = server.store, server.notify
        owner = source
        if failure == "parent_only":
            owner = NEW, (await store.fetch_session("node-b", "new"))["session_generation"]
        await guards.seed_question(notify, question_id="scheduled", producer=owner[0], generation=owner[1])
        fields = {"parent_stream_id": OLD} if failure in ("parent_only", "permitted_parent") else {}
        sid = await schedule(server, guard, owner, "scheduled", **fields)
        original = await guards.schedule_row(store, sid)
        expected = "transfer_schedule_custody_unknown"
        if failure == "rollback":
            save = journal.save

            def interrupted(conn, record):
                save(conn, record)
                if record["state"] == "committed":
                    for key in (qg.SPAWN_PREFIX + "bound-start", qg.SCHEDULE_PREFIX + sid):
                        assert qg._load(conn, key)["owner_stream_id"] == target[0]
                    raise journal.TransferError("interrupted")

            monkeypatch.setattr(journal, "save", interrupted)
            expected = "interrupted"
        elif failure == "permitted_parent":
            digest = (await binding(guard, "scheduled"))["action_sha256"]
            await permit_schedule(server, source, digest)
            assert (await binding(guard, "scheduled"))["decision"]["decision"] == "permit"
        elif failure == "missing_question":
            monkeypatch.setattr(server, "notify", None)
            expected = "transfer_question_custody_unknown"
        elif failure == "schedule_generation":
            await change_row(server,
                "UPDATE kv SET v=json_set(v,'$.owner_generation','wrong') WHERE k=?",
                (qg.SCHEDULE_PREFIX + sid,))
        elif failure == "receipt_target":
            await change_row(server,
                "UPDATE v2_operation_receipts SET target_id='other' WHERE request_id=?", (original["request_id"],))
        elif failure == "receipt":
            await change_row(server,
                "DELETE FROM v2_operation_receipts WHERE request_id=?", (original["request_id"],))
        saved = [await binding(guard, qid) for qid in ("pending", "scheduled")]
        with pytest.raises(journal.TransferError, match=expected):
            await server.host_transfer.commit(row)
        assert (await server.host_transfer.read(row["command_id"]))["state"] == "preparing"
        assert [await binding(guard, qid) for qid in ("pending", "scheduled")] == saved
        assert await guards.schedule_row(store, sid) == original
        assert await store.transfer_authority_state(*source) is None
        assert await store.transfer_authority_state(*target) == "prepared"
        await notify.project_host_transfer()
        assert (await guards.question_state(notify, "pending"))["producer_stream_id"] == OLD
        assert await attempt(server, source) == "question_pending"
        assert panes.starts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("exclusion", [
    {"_assistant_composite_question_proxy": True},
    {"context": {"schema": "HandoffModelChangeApprovalV1"}},
    {"context": '{"schema":"HandoffModelChangeApprovalV1"}'},
])
async def test_excluded_card_cannot_carry_a_guard(tmp_path, exclusion):
    async with pending(tmp_path) as (server, guard, row, source, target, panes, _):
        notify = server.notify
        before = await binding(guard)
        # Refresh an already-bound card to test the transfer boundary independently
        # of the guard's refusal to create a new proxy binding.
        question = await guards.question_state(notify, "pending")
        await notify._db.call("create_agent_question", envelope={**question["envelope"], **exclusion})
        await server.host_transfer.commit(row)
        await notify.project_host_transfer()
        assert (await guards.question_state(notify, "pending"))["producer_stream_id"] == source[0]
        assert await binding(guard) == before
        assert await attempt(server, target) == "question_guard_conflict"
        assert panes.starts == []


@pytest.mark.asyncio
async def test_restart_before_projection_recovers_pending_permission(tmp_path):
    async with pending(tmp_path) as (server, guard, row, source, target, panes, specs):
        before = await binding(guard)
        await server.host_transfer.commit(row)
        assert (await guards.question_state(server.notify, "pending"))["producer_stream_id"] == OLD

    async with restarted(tmp_path, panes, specs) as server:
        await server.notify.project_host_transfer()
        assert_moved(before, await binding(server.notify.question_guard), target)
        question = await guards.question_state(server.notify, "pending")
        assert (question["producer_stream_id"], question["state"]) == (target[0], "open")
        assert await attempt(server, source) == "authority_retired"
        assert await attempt(server, target) == "question_pending"
        assert panes.starts == []
        assert (await guards.card_answer(server.notify, question, "yes"))["type"] == "notification.resolve.ok"
        assert await attempt(server, target) == "spawn.ok"
        assert panes.starts == ["guarded"]
