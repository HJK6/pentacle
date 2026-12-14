"""A deferred direct self-close runs when the session's turn ends.

The reconciler sweep stays the backup; these tests drive the working-to-idle
transition the observers publish through ``Sessions.apply_live`` and never run
a sweep except where a case says so.
"""
import asyncio
import json

from hosts import Hosts
from reconciler import SessionReconciler
from store import SELF_CLOSE_INTENT_PREFIX
from test_approved_close_retry import ControlledTmux
from test_close_defer_and_attribution import HOST, WorkingTmux, _build
from test_direct_self_close_retry import _direct_request

SID = f"{HOST}:target"


async def _settled(predicate, timeout_s=3.0):
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.01)
    return await predicate()


async def _defer(store, server, sessions, request_id="original"):
    sessions.apply_live(SID, working=True, working_label="Working")
    reply = await server._on_close(await _direct_request(store, request_id))
    assert reply["type"] == "close.deferred" and reply["intent_saved"] is True, reply
    return (await store.self_close_intents())[0]


def _turn_ends(sessions, sid=SID):
    # What the presence capture observer publishes when the spinner clears.
    sessions.apply_live(sid, working=False, working_label="")


def test_deferred_self_close_runs_at_turn_end_without_a_sweep():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            await _defer(store, server, sessions)
            assert tmux.kills == 0
            tmux.text = "ready\n"
            _turn_ends(sessions)

            async def closed():
                return (await store.fetch_session(HOST, "target"))["status"] == "closed"

            async def settled():
                return await store.self_close_intents() == []

            assert await _settled(closed) and await _settled(settled)
            assert tmux.kills == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_working_pane_is_never_closed_by_the_trigger():
    async def run():
        tmux = WorkingTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            pending = await _defer(store, server, sessions)
            _turn_ends(sessions)  # stale overlay: the pane still shows its spinner
            await asyncio.sleep(0.3)
            assert tmux.kills == 0
            assert (await store.fetch_session(HOST, "target"))["status"] == "open"
            assert await store.self_close_intents() == [pending]
        finally:
            store.stop()

    asyncio.run(run())


def test_trigger_settles_one_intent_only():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            await store.open_session(HOST, "other", visibility="hidden")
            await sessions.refresh()
            await _defer(store, server, sessions)
            other_row = await store.fetch_session(HOST, "other")
            other_key = SELF_CLOSE_INTENT_PREFIX + json.dumps([f"{HOST}:other", other_row["session_generation"]])
            other_value = '{"request_id": "other", "reason": ""}'
            await store.put(other_key, other_value)
            sessions.apply_live(f"{HOST}:other", working=True)
            tmux.text = "ready\n"
            _turn_ends(sessions)

            async def closed():
                return (await store.fetch_session(HOST, "target"))["status"] == "closed"

            async def only_other_left():
                return await store.self_close_intents() == [(other_key, other_value)]

            assert await _settled(closed) and await _settled(only_other_left)
            assert (await store.fetch_session(HOST, "other"))["status"] == "open"
            assert await store.self_close_intents() == [(other_key, other_value)]
        finally:
            store.stop()

    asyncio.run(run())


def test_turn_end_racing_the_sweep_closes_and_audits_once():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            await _defer(store, server, sessions)
            tmux.text = "ready\n"
            reconciler = SessionReconciler(sessions, Hosts(local_host=HOST))
            _turn_ends(sessions)
            await asyncio.gather(reconciler.reconcile_once(), reconciler.reconcile_once())

            async def settled():
                return await store.self_close_intents() == []

            assert await _settled(settled)
            await asyncio.sleep(0.1)
            assert tmux.kills == 1
            assert (await store.fetch_session(HOST, "target"))["status"] == "closed"
            audit = await store.latest_close_audit(SID)
            assert audit["disposition"] != "refused", audit
            count = await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_close_audit WHERE stream_id=? AND disposition!='deferred'",
                (SID,)).fetchone()[0])
            assert count == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_stale_generation_is_refused_as_on_the_sweep_path():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            await _defer(store, server, sessions)
            await store.mark_closed(HOST, "target", closed_at="2026-12-14T00:00:00Z", pane_status="pane_dead")
            await store.open_session(HOST, "target", visibility="hidden")
            await sessions.refresh()
            tmux.alive = True
            tmux.text = "ready\n"
            sessions.apply_live(SID, working=True)
            _turn_ends(sessions)

            async def settled():
                return await store.self_close_intents() == []

            assert await _settled(settled)
            assert tmux.kills == 0
            assert (await store.fetch_session(HOST, "target"))["status"] == "open"
        finally:
            store.stop()

    asyncio.run(run())


def test_sweep_still_closes_when_the_trigger_misses():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            await _defer(store, server, sessions)
            tmux.text = "ready\n"  # no apply_live transition: the trigger never fires
            await SessionReconciler(sessions, Hosts(local_host=HOST)).reconcile_once()
            assert tmux.kills == 1 and await store.self_close_intents() == []
        finally:
            store.stop()

    asyncio.run(run())


def test_failed_close_racing_the_sweep_kills_once():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        calls, alerts = [], []
        record_alert = sessions._record_alert

        async def failing_terminate(name):
            calls.append(name)
            await asyncio.sleep(0.3)
            return "failed", "", {"reason": "no_deliverable_signal", "reap_status": "unknown", "survivors": []}

        async def counting_alert(kind, **fields):
            alerts.append(kind)
            return await record_alert(kind, **fields)

        sessions._terminate_pane = failing_terminate
        sessions._record_alert = counting_alert
        try:
            await _defer(store, server, sessions)
            tmux.text = "ready\n"
            _turn_ends(sessions)
            await asyncio.sleep(0.05)  # the turn-end close is inside its kill ladder
            await SessionReconciler(sessions, Hosts(local_host=HOST)).reconcile_once()

            async def settled():
                return await store.self_close_intents() == []

            assert await _settled(settled)
            await asyncio.sleep(0.5)
            assert len(calls) == 1 and alerts.count("close_failed") == 1
            refused = await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_close_audit WHERE stream_id=? AND disposition='refused'",
                (SID,)).fetchone()[0])
            assert refused == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_only_a_working_to_idle_edge_triggers():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            await _defer(store, server, sessions)
            tmux.text = "ready\n"
            sessions._apply_live(SID, {"working": False})  # idle without an edge
            sessions.apply_live(SID, working=False)
            await asyncio.sleep(1.0)  # a trigger closes an idle pane in about 0.3s
            assert tmux.kills == 0 and len(await store.self_close_intents()) == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_repeated_turn_ends_share_one_in_flight_retry(monkeypatch):
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        calls, release = [], asyncio.Event()
        retry = server._retry_self_close_intent

        async def held(key, value):
            calls.append(key)
            await release.wait()
            await retry(key, value)

        server._retry_self_close_intent = held
        try:
            await _defer(store, server, sessions)
            tmux.text = "ready\n"
            for _ in range(3):
                sessions.apply_live(SID, working=True)
                _turn_ends(sessions)
                await asyncio.sleep(0.05)
            assert len(calls) == 1
            release.set()

            async def closed():
                return (await store.fetch_session(HOST, "target"))["status"] == "closed"

            assert await _settled(closed)
        finally:
            store.stop()

    asyncio.run(run())


def test_the_closes_own_pane_check_is_not_a_turn_end():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        ended = []
        sessions.on_turn_end = ended.append
        try:
            sessions.apply_live(SID, working=True)
            tmux.text = "ready\n"
            row = await store.fetch_session(HOST, "target")
            assert await sessions._probe_capture_liveness(HOST, "target", row) == "idle"
            assert (sessions.get(SID) or {}).get("working") is False
            assert ended == []
        finally:
            store.stop()

    asyncio.run(run())


def test_server_close_cancels_pending_turn_end_closes():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        started = asyncio.Event()

        async def hung(_key, _value):
            started.set()
            await asyncio.sleep(3600)

        server._retry_self_close_intent = hung
        try:
            await _defer(store, server, sessions)
            _turn_ends(sessions)
            await asyncio.wait_for(started.wait(), 3)
            task, = server._turn_end_closes.values()
            await server.close()
            assert task.cancelled() and server._turn_end_closes == {}
        finally:
            store.stop()

    asyncio.run(run())


def test_object_intent_key_does_not_stop_the_turn_end_scan(caplog):
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            await store.put(SELF_CLOSE_INTENT_PREFIX + json.dumps({"stream": SID}), "{}")
            await _defer(store, server, sessions)
            tmux.text = "ready\n"
            _turn_ends(sessions)

            async def closed():
                return (await store.fetch_session(HOST, "target"))["status"] == "closed"

            assert await _settled(closed)
            await asyncio.sleep(0.1)
            assert "turn-end self-close retry failed" not in caplog.text
        finally:
            store.stop()

    asyncio.run(run())
