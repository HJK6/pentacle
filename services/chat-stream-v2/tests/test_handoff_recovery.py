"""Post-delivery failure boundaries on the production store, spawn and reconciler.

Only the provider panes are fake. Interruptions happen after the effect returns
or at a named durable commit. See test_handoff_recovery_socket for real panes.
"""

import asyncio
import json

import handoff
import pytest
from sessions import VerbError
from test_lifecycle_continuity import HOST, SOURCE, environment

TARGET = HOST + ":next"


async def request(store, sessions, opened, kind):
    source = await store.fetch_session(HOST, "source")
    actor = source
    if kind == "parent":
        actor = await opened("parent")
        await store.update_session(HOST, "source", parent_stream_id=actor["stream_id"])
    auth = {
        "token_verified": True,
        "stream_id": actor["stream_id"],
        "session_generation": actor["session_generation"],
    }
    if kind == "scheduled":
        auth.update(service_authenticated=True, service_actor="daemon:scheduler")
    return {
        "command": "run",
        "session_name": "next",
        "objective": "Recover ownership",
        "request_id": "first",
        "idempotency_key": "one",
        "handoff": True,
        "handoff_from_stream_id": SOURCE,
        "_auth_context": auth,
    }


async def status(ctl):
    reply = await ctl.spawn_status({"target": "one"}, HOST)
    (row,) = reply["outcomes"]
    assert row["request_id"] == "first" and row["state"] == "delivered"
    return row["handoff"]


async def timeout(*args, **kwargs):
    raise TimeoutError("temporary custody failure")


async def interrupt(*args, **kwargs):
    raise asyncio.CancelledError()


@pytest.mark.parametrize("kind", ["self", "parent", "scheduled"])
@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("target_open", [False, True])
def test_recovery_matrix(monkeypatch, kind, retired, target_open):
    async def run():
        async with environment() as (store, sessions, ctl, _, tmux, opened):
            msg = await request(store, sessions, opened, kind)
            source = await store.fetch_session(HOST, "source")
            reminder = await store.register_watch_wake(
                "wake",
                SOURCE,
                source["session_generation"],
                {"request_id": "later", "due_at": 200, "note": "later", "urgent": False},
                now=100,
            )
            with monkeypatch.context() as patch:
                patch.setattr(
                    store, "record_handoff_outcome" if retired else "transfer_watch_custody", interrupt
                )
                with pytest.raises(asyncio.CancelledError):
                    await ctl.spawn(msg, HOST)
            prior = await status(ctl)
            assert prior["kind"] == kind
            assert prior["state"] == "pending"
            assert bool(prior.get("closed_at")) == retired
            if not target_open:
                await sessions.close(HOST, "next")
            await ctl.reconcile_spawn_intents(limit=1, recurring=True)
            result = await status(ctl)
            assert result["source_generation"] == source["session_generation"]
            assert result["successor_generation"] == prior["successor_generation"]
            assert result["state"] == ("complete" if target_open else "incomplete"), result
            assert result["recovery"] == ("complete" if target_open else "manual")
            assert tmux.killed.count("source") == int(retired or target_open)
            assert ("next" in tmux.live) == target_open
            if target_open:
                (row,) = await store.list_watch_wake("wake", TARGET, result["successor_generation"])
                assert row["id"] == reminder["id"] and row["state"] == "active"
            else:
                assert result["error_code"] == "handoff_successor_closed"
                assert reminder["id"] in result["owners"][TARGET if retired else SOURCE]["reminders"]
            await ctl.reconcile_spawn_intents()
            assert await status(ctl) == result

    asyncio.run(run())


@pytest.mark.parametrize(
    "stage",
    [
        "children",
        "prompts",
        "work_lanes",
        "watch_custody",
        "custody",
        "source_close",
        "authority_carry",
        "receipt",
    ],
)
def test_interruption_after_committed_stage(monkeypatch, stage):
    async def run():
        async with environment() as (store, sessions, ctl, _, tmux, opened):
            msg = await request(store, sessions, opened, "self")
            await opened("child", parent_stream_id=SOURCE)
            save = handoff.Operation.record_step
            close = sessions._close_locked
            move = store.handoff_custody_move

            async def after_move(*args, **kwargs):
                await move(*args, **kwargs)
                raise asyncio.CancelledError()

            async def after_save(op, name, *args, **kwargs):
                await save(op, name, *args, **kwargs)
                if name == stage:
                    raise asyncio.CancelledError()

            async def after_close(*args, **kwargs):
                await close(*args, **kwargs)
                raise asyncio.CancelledError()

            with monkeypatch.context() as patch:
                patch.setattr(handoff.Operation, "record_step", after_save)
                if stage == "custody":
                    patch.setattr(store, "handoff_custody_move", after_move)
                if stage == "source_close":
                    patch.setattr(sessions, "_close_locked", after_close)
                if stage == "receipt":
                    patch.setattr(store, "record_handoff_outcome", interrupt)
                with pytest.raises(asyncio.CancelledError):
                    await ctl.spawn(msg, HOST)
            pending = await status(ctl)
            assert pending["state"] == "pending"
            await ctl.reconcile_spawn_intents()
            final = await status(ctl)
            assert final["state"] == "complete", final
            assert set(final["steps"]) == set(handoff.STEPS)
            assert final["children_moved"] == 1
            assert (await store.fetch_session(HOST, "child"))["parent_stream_id"] == TARGET
            assert tmux.killed == ["source"]
            with pytest.raises(handoff.LostClaim):
                await store.record_handoff_outcome(HOST, "next", "first", pending, {"state": "incomplete"})
            assert await status(ctl) == final

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure",
    [
        "unknown",
        "persistent",
        "missing_proof",
        "other_close",
        "reopened",
        "target_reopened",
        "stale_schedule",
        "parent_changed",
    ],
)
def test_manual_stops(monkeypatch, failure):
    async def run():
        async with environment() as (store, sessions, ctl, _, tmux, opened):
            msg = await request(
                store, sessions, opened, "parent" if failure == "parent_changed" else "scheduled"
            )
            calls = []

            async def fail(*args, **kwargs):
                calls.append(1)
                if failure == "unknown":
                    raise RuntimeError("private error text")
                await timeout()

            with monkeypatch.context() as patch:
                patch.setattr(store, "transfer_watch_custody", fail)
                first = await ctl.spawn(msg, HOST)
                assert first["handoff"]["stage"] == "watch_custody"
                if failure in ("missing_proof", "stale_schedule"):

                    def damage(conn):
                        with conn:
                            path = (
                                "$.handoff.source_generation"
                                if failure == "missing_proof"
                                else "$.handoff.authorization.scheduled_generation"
                            )
                            conn.execute(
                                "UPDATE v2_spawn_outcomes SET delivery_receipt=json_remove(delivery_receipt,?) "
                                "WHERE request_id='first'",
                                (path,),
                            )

                    await store.submit(damage)
                if failure in ("other_close", "reopened"):
                    await sessions.close(HOST, "source", close_kind="handed_off")
                    if failure == "reopened":
                        await opened("source")
                if failure == "target_reopened":
                    await sessions.close(HOST, "next")
                    await opened("next")
                if failure == "parent_changed":
                    await store.update_session(HOST, "source", parent_stream_id=None)
                    replay = await ctl.spawn(dict(msg, request_id="old-parent-retry"), HOST)
                    assert replay["handoff"] == first["handoff"]
                for _ in range(handoff.MAX_RETRIES + 2):
                    await ctl.reconcile_spawn_intents(limit=1, recurring=True)
            stopped = await status(ctl)
            assert stopped["recovery"] == "manual", stopped
            assert "spawn-status" in stopped["next_action"] and "private error" not in json.dumps(stopped)
            assert len(calls) == (handoff.MAX_RETRIES + 1 if failure == "persistent" else 1)
            assert "next" in tmux.live
            assert ("source" in tmux.live) == (failure != "other_close")
            await ctl.reconcile_spawn_intents()
            assert await status(ctl) == stopped

    asyncio.run(run())


@pytest.mark.parametrize("after_close", [False, True])
def test_duplicate_and_reconciler_observe_active_owner(monkeypatch, after_close):
    async def run():
        async with environment() as (store, sessions, ctl, _, tmux, opened):
            msg = await request(store, sessions, opened, "parent")
            arrived, release = asyncio.Event(), asyncio.Event()
            method = "record_handoff_outcome" if after_close else "handoff_custody_move"
            original = getattr(store, method)
            calls = []

            async def pause(*args, **kwargs):
                calls.append(1)
                arrived.set()
                await release.wait()
                return await original(*args, **kwargs)

            monkeypatch.setattr(store, method, pause)
            first = asyncio.create_task(ctl.spawn(msg, HOST))
            try:
                await asyncio.wait_for(arrived.wait(), 3)
                others = await asyncio.wait_for(
                    asyncio.gather(
                        ctl.spawn({**msg, "request_id": "again"}, HOST),
                        ctl.spawn(msg, HOST),
                        ctl.reconcile_spawn_intents(limit=1, recurring=True),
                    ),
                    3,
                )
                assert all(reply["handoff"]["state"] == "pending" for reply in others[:2])
                assert calls == [1]
                with pytest.raises(VerbError) as changed:
                    await ctl.spawn({**msg, "objective": "different"}, HOST)
                assert changed.value.code == "idempotency_key_conflict"
            finally:
                release.set()
                reply = await asyncio.wait_for(first, 3)
            assert reply["handoff"]["state"] == "complete", reply["handoff"]
            assert tmux.killed == ["source"]
            assert (await ctl.spawn({**msg, "request_id": "last"}, HOST))["handoff"] == reply["handoff"]

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["before_carry", "after_carry", "new_grant"])
def test_retirement_and_grant_proof(monkeypatch, boundary):
    from spawnctl import SpawnCtl
    from test_lifecycle_authority import OPERATOR, SpawnTmux, scenario

    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")

    async def run(env):
        env.tmux = env.sessions.tmux = SpawnTmux()
        await env.open(
            "old",
            role="assistant",
            token_hash="old-hash",
            provider="claude",
            effective_model="claude-opus-4-8",
            effective_effort="high",
        )
        await env.mutate(OPERATOR, "designate", target="old", request_id="original")
        source = await env.seat("old")
        ctl = SpawnCtl(env.store, env.sessions, tmux=env.tmux)
        msg = {
            "request_id": "first",
            "idempotency_key": "one",
            "session_name": "next",
            "objective": "Continue assistant",
            "command": "stub",
            "ready_marker": "READY",
            "handoff": True,
            "handoff_from_stream_id": "node-a:old",
            "role": "assistant",
        }
        original = env.store.lifecycle_authority_carry_on_handoff

        async def crash(*args, **kwargs):
            if boundary == "after_carry":
                await original(*args, **kwargs)
            raise asyncio.CancelledError()

        with monkeypatch.context() as patch:
            patch.setattr(env.store, "lifecycle_authority_carry_on_handoff", crash)
            with pytest.raises(asyncio.CancelledError):
                await ctl.spawn(dict(msg, _auth_context=source), "node-a")
        if boundary == "new_grant":
            await env.mutate(OPERATOR, "designate", target="next", request_id="replacement")
        before = await env.grant()
        retired = {"retired_handoff_owner": {**source, "token_hash": "old-hash"}}
        replay = await ctl.spawn(dict(msg, request_id="again", _auth_context=retired), "node-a")
        assert replay["do_not_respawn"] and replay["handoff"]["state"] == "pending"
        assert await env.grant() == before
        await ctl.reconcile_spawn_intents()
        (outcome,) = (await ctl.spawn_status({"target": "one"}, "node-a"))["outcomes"]
        result = outcome["handoff"]
        if boundary == "new_grant":
            assert result["recovery"] == "manual" and result["error_code"] == "handoff_grant_changed"
            assert await env.grant() == before
        else:
            assert result["state"] == "complete", result
            assert (await env.grant())["revision"] == 2
            assert (await env.grant())["stream_id"] == "node-a:next"
        assert env.tmux.created == 1 and env.tmux.killed == ["old"]

    scenario(run)


@pytest.mark.parametrize(
    "case", ["front_desk", "front_desk_stale_row", "front_desk_restart", "front_desk_reopened", "legacy", "legacy_refused"]
)
def test_protected_handoff_authority_mode(monkeypatch, tmp_path, case):
    from unittest.mock import AsyncMock

    from spawnctl import SpawnCtl
    from test_lifecycle_authority import OPERATOR, SpawnTmux, scenario

    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")
    path = str(tmp_path / "handoff.db")
    tmux = SpawnTmux()
    carried = AsyncMock()
    interrupted = case in {"front_desk_restart", "front_desk_reopened", "legacy_refused"}

    def controller(env):
        env.tmux = env.sessions.tmux = tmux
        if case.startswith("front_desk"):
            env.store.lifecycle_front_desk = {
                "name": "assistant",
                "env_binding": {"stream_id": "node-a:old", "generation": source["session_generation"]},
            }
        ctl = SpawnCtl(env.store, env.sessions, tmux=tmux)
        ctl.hooks.on_authority_carried = carried
        return ctl

    async def start(env):
        nonlocal source, original
        env.tmux = env.sessions.tmux = tmux
        await env.open("old", role="assistant", token_hash="old-hash", provider="claude",
                       effective_model="claude-opus-4-8", effective_effort="high")
        await env.mutate(OPERATOR, "designate", target="old", request_id="original")
        source = await env.seat("old")
        if case == "front_desk_stale_row":
            def stale(conn):
                with conn:
                    conn.execute("UPDATE v2_lifecycle_manager SET session_generation='stale' WHERE id=1")

            await env.store.submit(stale)
        original = await env.grant()
        assert original["stream_id"] == source["stream_id"]
        assert (original["session_generation"] == source["session_generation"]) == (case != "front_desk_stale_row")
        ctl = controller(env)
        msg = {
            "request_id": "first", "idempotency_key": "one", "session_name": "next",
            "objective": "Continue assistant", "command": "stub", "ready_marker": "READY",
            "handoff": True, "handoff_from_stream_id": source["stream_id"], "role": "assistant",
            "_auth_context": source,
        }
        if interrupted:
            with monkeypatch.context() as patch:
                patch.setattr(handoff.Operation, "carry", interrupt)
                with pytest.raises(asyncio.CancelledError):
                    await ctl.spawn(msg, "node-a")
            pending = await env.store.get_spawn_outcome("node-a", "next")
            assert pending["delivery_receipt"]["handoff"]["stage"] == "authority_carry"
        else:
            reply = await ctl.spawn(msg, "node-a")
            assert reply["handoff"]["state"] == "complete", reply["handoff"]
        old = await env.store.fetch_session("node-a", "old")
        assert old["session_generation"] == source["session_generation"]
        assert old["status"] == "closed" and old["close_kind"] == "handed_off"

    async def restart(env):
        ctl = controller(env)
        if case == "legacy_refused":
            # Exercise the real carry transaction's eligibility check.
            await env.store.update_session("node-a", "next", bootstrap_state="failed")
        if case == "front_desk_reopened":
            await env.open("old", role="assistant")
            assert await env.gen("old") != source["session_generation"]
        await ctl.reconcile_spawn_intents()
        (outcome,) = (await ctl.spawn_status({"target": "one"}, "node-a"))["outcomes"]
        result = outcome["handoff"]
        await ctl.reconcile_spawn_intents()
        (again,) = (await ctl.spawn_status({"target": "one"}, "node-a"))["outcomes"]
        assert again["handoff"] == result
        assert tmux.created == 1 and tmux.killed == ["old"] and "next" in tmux.live
        assert result["successor_generation"] == await env.gen("next")
        transfers = [row for row in await env.audit() if row["action"] == "handoff_transfer"]
        if case == "legacy":
            assert [row["result"] for row in transfers] == ["applied"]
            assert result["carried_grant"] == await env.grant()
            assert result["carried_grant"]["session_generation"] == await env.gen("next")
            carried.assert_awaited_once()
        else:
            assert await env.grant() == original and "carried_grant" not in result
            carried.assert_not_awaited()
            if case == "legacy_refused":
                assert [row["refusal_code"] for row in transfers] == ["authority_target_not_ready"]
                assert result["error_code"] == "handoff_grant_unconfirmed"
                assert result["recovery"] == "manual" and result["stage"] == "authority_carry"
                return
            assert not transfers
            if case == "front_desk_reopened":
                assert result["recovery"] == "manual" and result["error_code"] == "handoff_source_changed"
                return
        assert result["state"] == "complete", result
        assert result["steps"]["authority_carry"] == "done"

    source = original = None
    scenario(start, path=path)
    scenario(restart, path=path)


@pytest.mark.parametrize("interrupted", [False, True])
def test_fired_dispatch_resumes_without_resubmission(tmp_path, monkeypatch, interrupted):
    import hashlib

    from spawnctl import SpawnCtl
    from store import STREAM_TOKEN_HASH_VERSION
    from test_lifecycle_authority import OPERATOR, SpawnTmux, scenario
    from test_window_schedule_contract import SPEC, RouteProbeSpecs, future_time
    from watch_wake import WatchWake
    from window_schedule import WindowSchedule

    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")

    async def run(env):
        env.tmux = env.sessions.tmux = SpawnTmux()
        await env.open(
            "old",
            role="assistant",
            provider="claude",
            effective_model="claude-opus-4-8",
            effective_effort="high",
            spec_ids=[SPEC],
            spec_binding_provenance=[
                {
                    "spec_id": SPEC,
                    "provenance": "spawn_explicit",
                    "granting_principal": "operator:fixture",
                    "granted_at": "2026-09-28T00:00:00Z",
                }
            ],
        )
        await env.mutate(OPERATOR, "designate", target="old", request_id="original")
        ctl = SpawnCtl(env.store, env.sessions, tmux=env.tmux, specs=RouteProbeSpecs.rooted(tmp_path, SPEC))
        from launch import local_machine

        ctl.machine = local_machine("node-a", cwd=str(tmp_path))
        surface = WindowSchedule(env.store, env.sessions, None, ctl, local_host="node-a")
        surface.mark_store_ready()
        inserted = await surface.schedule_insert(
            {
                "type": "schedule.insert",
                "request_id": "aef22548-ca54-4622-a5f0-c5526fce1f58",
                "from_stream_id": "node-a:old",
                "_auth_context": await env.seat("old"),
                "handoff": True,
                "handoff_from_stream_id": "node-a:old",
                "role": "assistant",
                "spec_ids": [SPEC],
                "objective": "Continue",
                "fires_at_utc": future_time(),
                "reparent_children": True,
            }
        )
        schedule = inserted["schedule"]
        calls = []
        spawn = ctl.spawn

        async def launch(msg, host):
            calls.append(msg)
            # Use the actual dispatch identity and measured admission but a
            # disposable explicit command instead of a provider installation.
            return await spawn(dict(msg, command="stub", ready_marker="READY", session_name="next"), host)

        monkeypatch.setattr(ctl, "spawn", launch)
        wake = WatchWake(env.store, env.sessions, clock=lambda: 100)
        token = "disposable-source"
        await env.store.grant_stream_token(
            "node-a", "old", hashlib.sha256(token.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION
        )
        actor = await env.seat("old")
        message = {
            "type": "wake.register",
            "request_id": "late",
            "in": "1h",
            "_auth_context": actor,
            "stream_token": token,
        }
        create = env.tmux.new_session
        lock = env.sessions._lifecycle_lock
        arrived = asyncio.Event()
        mutation = None

        def observed(host, name):
            current = lock(host, name)
            if name == "old" and current.locked():
                arrived.set()
            return current

        async def during_boot(*args, **kwargs):
            nonlocal mutation
            mutation = asyncio.create_task(wake.handle(message))
            await asyncio.wait_for(arrived.wait(), 3)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(mutation), 0)
            return await create(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(env.sessions, "_lifecycle_lock", observed)
            patch.setattr(env.tmux, "new_session", during_boot)
            if interrupted:
                patch.setattr(env.store, "transfer_watch_custody", timeout)
            await surface._fire_schedule(schedule["schedule_id"])
        response = await asyncio.wait_for(mutation, 3)
        state = await env.store.submit(
            lambda conn: conn.execute(
                "SELECT state FROM v2_schedules WHERE schedule_id=?", (schedule["schedule_id"],)
            ).fetchone()[0]
        )
        assert state == "fired"
        key = calls[0]["idempotency_key"]

        async def read():
            (row,) = (await ctl.spawn_status({"target": key}, "node-a"))["outcomes"]
            return row["handoff"]

        if interrupted:
            assert (await read())["state"] == "incomplete"
            replay = await wake.handle(message)
            assert response["ok"] and replay["wake"]["id"] == response["wake"]["id"]
        else:
            assert response["error_code"] == "stale_generation"
        await ctl.reconcile_spawn_intents(limit=1, recurring=True)
        result = await read()
        assert result["state"] == "complete", result
        rows = await env.store.list_watch_wake("wake", "node-a:next", result["successor_generation"])
        assert [r["request_id"] for r in rows] == (["late"] if interrupted else [])
        assert await env.store.evaluate_watch_wake({}, now=3701) == int(interrupted)
        assert await env.store.evaluate_watch_wake({}, now=3702) == 0
        assert len(calls) == 1 and env.tmux.created == 1
        assert (await env.grant())["stream_id"] == "node-a:next"

    scenario(run)


@pytest.mark.parametrize("first", ["daemon", "parent"])
def test_only_one_claimant_recovers_late_arrivals(monkeypatch, first):
    async def run():
        async with environment() as (store, sessions, ctl, _, tmux, opened):
            msg = await request(store, sessions, opened, "parent")
            with monkeypatch.context() as patch:
                patch.setattr(store, "transfer_watch_custody", timeout)
                receipt = (await ctl.spawn(msg, HOST))["handoff"]
            assert receipt["recovery"] == "retryable"
            wake = await store.register_watch_wake(
                "wake",
                SOURCE,
                receipt["source_generation"],
                {"request_id": "late", "due_at": 200, "note": "late", "urgent": False},
                now=100,
            )
            arrived, release = asyncio.Event(), asyncio.Event()
            transfer = store.transfer_watch_custody
            calls = []

            async def wait(*args, **kwargs):
                calls.append(args)
                arrived.set()
                await release.wait()
                return await transfer(*args, **kwargs)

            monkeypatch.setattr(store, "transfer_watch_custody", wait)

            def retry(key):
                return ctl.spawn({**msg, "request_id": key}, HOST)

            winner = asyncio.create_task(
                ctl.reconcile_spawn_intents() if first == "daemon" else retry("retry")
            )
            try:
                await asyncio.wait_for(arrived.wait(), 3)
                duplicates = [retry("dup1"), retry("dup2")]
                if first == "parent":
                    duplicates.append(ctl.reconcile_spawn_intents())
                results = await asyncio.wait_for(asyncio.gather(*duplicates), 3)
                for result in results[:2]:
                    assert result["handoff"]["state"] == "pending" and result["admitted_count"] == 1
            finally:
                release.set()
                await asyncio.wait_for(winner, 3)
            final = await status(ctl)
            assert final["state"] == "complete" and final["retries"] == len(calls) == 1
            assert tmux.killed == ["source"]
            assert (await retry("again"))["handoff"] == final
            (late,) = await store.list_watch_wake("wake", TARGET, final["successor_generation"])
            assert late["id"] == wake["id"]
            assert await store.evaluate_watch_wake({}, now=200) == 1
            assert await store.evaluate_watch_wake({}, now=201) == 0

    asyncio.run(run())


@pytest.mark.parametrize("later", ["unchanged", "replace", "lead.clear", "park", "finish"])
def test_recovery_respects_later_thread_decisions(tmp_path, monkeypatch, later):
    from test_thread_lead_moves import (
        auth,
        command,
        journey,
        lead_events,
        seat,
        set_lead,
    )

    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            source, generation = h.source
            target, target_gen = await seat(h, "successor", handoff_from_stream_id=source)

            def reserve(conn):  # as the spawn claim does before any pane
                with conn:
                    conn.execute("INSERT INTO v2_handoff_successors VALUES (?, ?, 'node-a', 'successor', ?, 'first', 'one', 0)",
                                 (source, generation, target_gen))

            await h.store.submit(reserve)
            msg = {"handoff_from_stream_id": source, "_auth_context": auth(h.source)}
            receipt = handoff.pending(
                msg,
                {"session_generation": generation},
                target,
                target_gen,
                daemon="node-a",
                request_id="first",
                key="one",
                payload_hash="digest",
                grant=None,
            )
            await h.store.set_spawn_outcome(
                "node-a",
                "successor",
                "delivered",
                request_id="first",
                idempotency_key="one",
                request_payload_hash="digest",
                delivery_receipt={"handoff": receipt},
            )
            before = await h.store.submit(lead_events)
            with monkeypatch.context() as patch:
                patch.setattr(h.store, "transfer_watch_custody", timeout)
                await h.ctl.reconcile_spawn_intents()
            assert await h.store.submit(lead_events) == before + [
                (h.thread, "lead_set", target, target_gen, source, generation)
            ]
            if later == "replace":
                other, _ = await seat(h, "replacement")
                await command(h, "lead.set", h.thread, stream=other)
            elif later != "unchanged":
                await command(h, later, h.thread)
            events = await h.store.submit(lead_events)
            await h.ctl.reconcile_spawn_intents()
            result = await h.store.get_spawn_outcome("node-a", "successor")
            assert result["delivery_receipt"]["handoff"]["state"] == "complete", result
            assert await h.store.submit(lead_events) == events

    asyncio.run(run())


def test_unrelated_actor_cannot_admit_or_resume_handoff(monkeypatch):
    async def run():
        async with environment() as (store, sessions, ctl, _, tmux, opened):
            msg = await request(store, sessions, opened, "parent")
            unrelated = await opened("unrelated")
            forged = dict(
                msg,
                _auth_context={
                    "token_verified": True,
                    "stream_id": unrelated["stream_id"],
                    "session_generation": unrelated["session_generation"],
                },
            )
            with pytest.raises(VerbError) as denied:
                await ctl.spawn(forged, HOST)
            assert denied.value.code == "seat_mutation_unauthorized"
            assert "next" not in tmux.live
            with monkeypatch.context() as patch:
                patch.setattr(store, "transfer_watch_custody", timeout)
                prior = (await ctl.spawn(msg, HOST))["handoff"]
            with pytest.raises(VerbError) as conflict:
                await ctl.spawn(dict(forged, request_id="other"), HOST)
            assert conflict.value.code == "idempotency_key_conflict"
            assert await status(ctl) == prior
            assert (await ctl.spawn(dict(msg, request_id="resume"), HOST))["handoff"]["state"] == "complete"

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["before_close", "after_commit", "successor_closed"])
def test_recovery_after_notice_commit_preserves_one_notice_and_hold(monkeypatch, stop):
    from test_handoff_custody import enqueue, hold_for, notice

    async def run():
        async with environment() as (store, sessions, ctl, _, tmux, opened):
            msg = await request(store, sessions, opened, "self")
            await enqueue(store, "unique", msg["_auth_context"]["session_generation"])
            hold = await hold_for(store, SOURCE)
            move = store.handoff_custody_move

            async def interrupt_after_commit(*args, **kwargs):
                moved = await move(*args, **kwargs)
                assert moved["notice_ids"] == ["unique"] and moved["hold_ids"] == [hold["id"]]
                raise asyncio.CancelledError()

            with monkeypatch.context() as patch:
                if stop == "before_close":
                    patch.setattr(sessions, "_close_locked", interrupt)
                else:
                    patch.setattr(store, "handoff_custody_move", interrupt_after_commit)
                with pytest.raises(asyncio.CancelledError):
                    await ctl.spawn(msg, HOST)
            prior = await status(ctl)
            committed = await notice(store, "unique")
            assert committed["recipient_stream_id"] == TARGET
            closed = stop == "successor_closed"
            if closed:
                await sessions.close(HOST, "next")
            await ctl.reconcile_spawn_intents()
            final = await status(ctl)
            assert final["state"] == ("incomplete" if closed else "complete")
            assert final["recovery"] == ("manual" if closed else "complete")
            assert prior.get("notice_ids") == final.get("notice_ids") == ["unique"]
            assert prior.get("hold_ids") == final.get("hold_ids") == [hold["id"]]
            assert final["notices_moved"] == final["holds_moved"] == 1
            assert await notice(store, "unique") == committed
            if closed:
                assert final["stage"] == "successor"
                assert final["error_code"] == "handoff_successor_closed"
                assert "source" in tmux.live
            else:
                assert tmux.killed == ["source"]

    asyncio.run(run())


def test_delivery_contract_classifies_each_responsibility_on_every_path():
    """The public table is the classification. There is no runtime feature registry."""
    from pathlib import Path

    required = {
        "Questions",
        "Thread questions",
        "Consent and proxy questions",
        "Answers",
        "Guarded actions",
        "Timers",
        "Child watches",
        "Cancellations",
        "Notices",
        "Children",
        "Lane leads",
        "Thread leads",
        "Pending replies",
        "Grants",
        "Spec assignments",
        "Account choice",
        "Holds",
        "Release authority",
        "Schedules",
        "Recurring rules",
    }
    contract = Path(__file__).resolve().parents[3] / "docs" / "handoff_delivery.md"
    header, _, *rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in contract.read_text().splitlines()
        if line.startswith("|")
    ]
    assert header == [
        "Responsibility",
        "Self or parent handoff",
        "Scheduled handoff",
        "Committed host transfer",
    ]
    assert len(rows) == len(required)
    assert {row[0] for row in rows} == required
    for row in rows:
        assert len(row) == len(header), row
        for path, cell in zip(header[1:], row[1:]):
            choice, _, reason = cell.partition(" ")
            assert choice in {"Transfer", "Expire", "Exempt"} and reason.strip(), (row[0], path)


def test_lead_replacement_without_handoff_does_not_move_custody(tmp_path):
    from notify import Notify
    from test_question_contract_d3 import _ask
    from test_thread_lead_moves import command, journey, seat, set_lead

    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            source, generation = h.source
            other = await seat(h, "replacement")
            notify = Notify(str(tmp_path / "isolated-questions.db"), sessions=h.server.sessions)
            await notify.start()
            try:
                assert (await notify.prompt(_ask("owned", producer=source)))["type"] == "prompt.ask.ok"
                wake = await h.store.register_watch_wake(
                    "wake",
                    *h.source,
                    {"request_id": "original", "due_at": 200, "note": "keep me", "urgent": False},
                    now=100,
                )
                await command(h, "lead.set", h.thread, stream=other[0])
                assert (await notify.handoff_question_state("owned")) == {
                    "state": "open",
                    "producer_stream_id": source,
                    "producer_session_generation": generation,
                }
                (current,) = await h.store.list_watch_wake("wake", *h.source)
                assert current["id"] == wake["id"]
                await h.server.sessions.close("node-a", "source", operator_confirm=True)
                await notify.expire_questions_for_closed_producer(source, generation=generation)
                assert (await notify.handoff_question_state("owned"))["state"] == "expired"
                assert not await h.store.list_watch_wake("wake", *other)
            finally:
                await notify.stop()

    asyncio.run(run())


def test_foreign_daemon_and_ambiguous_mapping_do_not_move(monkeypatch):
    import store_watch_wake

    async def run():
        async with environment() as (store, sessions, ctl, _, tmux, opened):
            msg = await request(store, sessions, opened, "parent")
            finish = ctl._finish_handoff
            wake = {"request_id": "overlap", "due_at": 200, "note": "keep me", "urgent": False}
            source = await store.fetch_session(HOST, "source")
            await store.register_watch_wake("wake", SOURCE, source["session_generation"], wake, now=100)

            async def collide(msg, successor):
                gen = (await store.fetch_session(HOST, "next"))["session_generation"]
                await store.register_watch_wake("wake", successor, gen, wake, now=100)
                return await finish(msg, successor)

            monkeypatch.setattr(ctl, "_finish_handoff", collide)
            prior = (await ctl.spawn(msg, HOST))["handoff"]
            assert prior["error_code"] == "watch_request_conflict"
            with monkeypatch.context() as patch:
                patch.setattr(sessions, "local_host", "other")
                await ctl.reconcile_spawn_intents()
                assert await status(ctl) == prior
            from types import SimpleNamespace

            monkeypatch.setattr(
                store_watch_wake, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="overlap"))
            )
            await ctl.reconcile_spawn_intents()
            result = await status(ctl)
            assert result["recovery"] == "manual" and result["error_code"] == "ambiguous_watch_request"
            for sid, gen in [(SOURCE, prior["source_generation"]), (TARGET, prior["successor_generation"])]:
                (item,) = await store.list_watch_wake("wake", sid, gen)
                assert item["request_id"] == "overlap" and item["state"] == "active"
            assert tmux.killed == []

    asyncio.run(run())
