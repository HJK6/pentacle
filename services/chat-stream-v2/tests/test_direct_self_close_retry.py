"""Direct self-close replay at the route and durable intent boundaries."""
import asyncio
import json
from unittest.mock import Mock

import pytest

from hosts import Hosts
from reconciler import SessionReconciler
from sessions import VerbError
from store import SELF_CLOSE_INTENT_PREFIX
import store_host_transfer as transfer
from test_approved_close_retry import HOST as RULING_HOST, ControlledTmux, journey
from test_close_defer_and_attribution import HOST, WorkingTmux, _build, _operator


async def _direct_request(store, request_id, *, host=HOST):
    row = await store.fetch_session(host, "target")
    return {
        "type": "close", "host": host, "session_name": "target", "request_id": request_id,
        "_auth_context": {"token_verified": True, "stream_id": f"{host}:target",
                          "session_generation": row["session_generation"]},
    }


class NonlivePane(ControlledTmux):
    def __init__(self, state):
        super().__init__()
        self.alive = self.capture_ok = False
        self.state = state
        self.probes = self.captures = 0

    async def session_state(self, _name):
        self.probes += 1
        return self.state

    async def capture_checked(self, name, **kwargs):
        self.captures += 1
        return await super().capture_checked(name, **kwargs)


@pytest.mark.parametrize("peer", [False, True], ids=["local", "peer"])
@pytest.mark.parametrize("state", ["gone", "unreachable"])
def test_self_close_distinguishes_confirmed_absence_from_unknown(state, peer, monkeypatch):
    async def run():
        tmux = NonlivePane(state)
        store, sessions, server = await _build(tmux, "target")
        try:
            hosts = Hosts(local_host=HOST)
            host = "fixture-peer" if peer else HOST
            if peer:
                monkeypatch.setattr(hosts, "known", lambda _host: True)
                monkeypatch.setattr(hosts, "tmux_for", lambda _host: tmux)
                sessions.hosts = hosts
                await store.open_session(host, "target")
            request = await _direct_request(store, "self-close", host=host)
            generation = request["_auth_context"]["session_generation"]
            reply = await server._on_close(request)
            if state == "gone":
                assert reply["type"] == "close.ok", reply
                assert tmux.probes == 1 and tmux.captures == 0
            else:
                assert reply["type"] == "close.deferred" and reply["intent_saved"] is True
                assert tmux.probes == 1
                pending, = await store.self_close_intents()
                reconciler = SessionReconciler(sessions, hosts)
                # Even a frame that looks idle cannot prove absence after an
                # unknown existence probe.
                tmux.capture_ok, tmux.text = True, "ready\n"
                await reconciler.reconcile_once()
                row = await store.fetch_session(host, "target")
                assert row["status"] == "open" and await store.self_close_intents() == [pending]
                assert tmux.probes == 2
                captures = tmux.captures
                tmux.state = "gone"
                await reconciler.reconcile_once()
                assert tmux.probes == 3 and tmux.captures == captures
            row = await store.fetch_session(host, "target")
            assert (row["status"], row["session_generation"]) == ("closed", generation)
            assert tmux.kills == 0 and await store.self_close_intents() == []
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("actor", ["operator", "parent"])
def test_nonself_metadata_close_keeps_existing_no_pane_path(actor):
    async def run():
        tmux = NonlivePane("unreachable")
        store, _, server = await _build(tmux, "target")
        try:
            request = await _direct_request(store, "control")
            if actor == "parent":
                parent = await store.open_session(HOST, "parent")
                await store.update_session(HOST, "target", parent_stream_id=f"{HOST}:parent")
                request["_auth_context"] = {"token_verified": True, "stream_id": f"{HOST}:parent",
                                            "session_generation": parent["session_generation"]}
            else:
                request["_auth_context"] = _operator()
            if actor == "parent":
                # Retain the historical test ID: a parent's close is guarded,
                # and liveness neither alive nor proven gone is refused.
                with pytest.raises(VerbError) as refused:
                    await server._on_close(request)
                assert refused.value.code == "session_working" and tmux.kills == 0
                assert (await store.fetch_session(HOST, "target"))["status"] == "open"
            else:
                assert (await server._on_close(request))["type"] == "close.ok"
                assert tmux.probes == tmux.captures == tmux.kills == 0
            assert await store.self_close_intents() == []
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["malformed-key", "settlement-error", "scan-error"])
def test_self_close_fault_does_not_interrupt_reconcile(fault, monkeypatch):
    async def run():
        store, sessions, server = await _build(WorkingTmux(), "target")
        try:
            reconciler = SessionReconciler(sessions, Hosts(local_host=HOST))
            broken_key = SELF_CLOSE_INTENT_PREFIX + "!malformed"
            if fault == "malformed-key":
                await store.put(broken_key, "{}")
            elif fault == "settlement-error":
                await server._on_close(await _direct_request(store, "first"))
                (broken_key, _), = await store.self_close_intents()
                settle = store.settle_self_close_intent

                async def fail_one_settlement(key, *args, **kwargs):
                    if key == broken_key:
                        raise RuntimeError("simulated settlement failure")
                    await settle(key, *args, **kwargs)

                monkeypatch.setattr(store, "settle_self_close_intent", fail_one_settlement)
            else:
                async def fail_scan():
                    raise RuntimeError("simulated intent scan failure")

                monkeypatch.setattr(store, "self_close_intents", fail_scan)
            survivor_passes = []
            reconcile_survivors = reconciler._reconcile_closed_survivors

            async def observe_survivor_pass(counters):
                survivor_passes.append(True)
                await reconcile_survivors(counters)

            monkeypatch.setattr(reconciler, "_reconcile_closed_survivors", observe_survivor_pass)
            if fault != "scan-error":
                row = await store.open_session(HOST, "zz-good")
                good_key = SELF_CLOSE_INTENT_PREFIX + json.dumps([f"{HOST}:zz-good", row["session_generation"]])
                await store.put(good_key, json.dumps({"request_id": "second", "reason": "finished"}))
                # Force a terminal route result so the next intent's settlement
                # proves it ran despite the previous failure.
                async def closed(_message, *, retry_self_close):
                    return {"type": "close.ok"}

                monkeypatch.setattr(server, "_on_close", closed)
            await reconciler.reconcile_once()
            assert survivor_passes == [True]
            if fault != "scan-error":
                assert await store.get(good_key) is None
                assert (await store.get(broken_key) is None) is (fault == "malformed-key")
        finally:
            store.stop()

    asyncio.run(run())


def test_busy_self_close_retries_keep_only_the_first_audit_and_alert():
    async def run():
        store, sessions, server = await _build(WorkingTmux(), "target")
        try:
            sessions.alerts = Mock()
            stream_id = f"{HOST}:target"
            reply = await server._on_close(await _direct_request(store, "original"))
            assert reply["type"] == "close.deferred"
            first_audit = await store.latest_close_audit(stream_id)
            first_alerts = sessions.alerts.emit.call_args_list.copy()
            assert first_audit["disposition"] == "deferred"
            assert len(first_alerts) == 1 and first_alerts[0].args == ("close_deferred",)
            reconciler = SessionReconciler(sessions, Hosts(local_host=HOST))
            for _ in range(2):
                await reconciler.reconcile_once()
            count = await store.submit(lambda conn: conn.execute(
                "SELECT count(*) FROM v2_close_audit WHERE stream_id=?", (stream_id,),
            ).fetchone()[0])
            assert count == 1
            assert await store.latest_close_audit(stream_id) == first_audit
            assert sessions.alerts.emit.call_args_list == first_alerts
            assert reply["intent_saved"] is True
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("explicit_defer", [False, True])
def test_approved_self_close_has_only_the_ruling_retry_owner(explicit_defer):
    async def run():
        async with journey() as env:
            request = {"type": "close", "host": RULING_HOST, "session_name": "lane",
                       "request_id": "self-ruling", "_auth_context": await env.auth("lane")}
            if explicit_defer:
                request["defer_if_working"] = True
            reply = await env.server._on_close(request)
            assert reply["type"] == "close.pending_ruling", reply
            await env.rulings.stop()
            env.rid = reply["ruling_request_id"]
            approved = await env.approve()
            assert approved["outcome"]["type"] == ("close.deferred" if explicit_defer else "close.ok")
            assert "intent_saved" not in approved["outcome"]
            assert env.tmux.kills == (0 if explicit_defer else 1)
            assert await env.store.self_close_intents() == []
            env.tmux.text = "ready\n"
            await env.rulings.tick()
            assert env.tmux.kills == 1 and (await env.row())["state"] == "done"

    asyncio.run(run())


@pytest.mark.parametrize(("outcome", "retained"), [
    ("close.deferred", True), ("authority_prepared", True), ("work_observation_changed", True),
    ("close.pending_ruling", False), ("close.failed", False), ("authority_retired", False),
    ("unexpected", False),
])
def test_direct_self_close_replay_revalidates_actor_and_settles(outcome, retained, monkeypatch):
    async def run():
        store, sessions, server = await _build(WorkingTmux(), "target")
        try:
            request = await _direct_request(store, "original")
            auth = request["_auth_context"]
            actor = (auth["stream_id"], auth["session_generation"])
            request.update(reason="finished", ac_claim={"id": "test"}, force=True,
                           operator_confirm=True, operator_override=True, reap=True,
                           requires_idle=True, defer_if_working=True)
            assert (await server._on_close(request))["type"] == "close.deferred"
            saved, = await store.self_close_intents()
            assert json.loads(saved[1]) == {"request_id": "original", "reason": "finished"}

            actor_checks = []
            route_calls = []
            normal_check = store.require_current_actor
            lock = server.host_transfer.actor_lock(actor)

            async def observe_check(*actual):
                assert actual == actor
                actor_checks.append((lock.locked(), transfer.actor_context.get()))
                await normal_check(*actual)
                if outcome.startswith("authority_") and len(actor_checks) == 2:
                    raise transfer.TransferError(outcome)

            async def route(message, *, retry_self_close):
                route_calls.append((message, retry_self_close, lock.locked(), transfer.actor_context.get()))
                if outcome == "work_observation_changed":
                    raise VerbError(outcome, "attendance changed")
                if outcome == "unexpected":
                    raise RuntimeError("simulated route failure")
                return {"type": outcome, "error_code": "close_failed" if outcome == "close.failed" else None}

            # Inject the route outcomes that otherwise require external policy
            # transitions or an implementation fault inside the close call.
            monkeypatch.setattr(store, "require_current_actor", observe_check)
            monkeypatch.setattr(server, "_on_close", route)
            await SessionReconciler(sessions, Hosts(local_host=HOST)).reconcile_once()
            assert actor_checks == [(False, None), (True, actor)]
            assert transfer.actor_context.get() is None
            expected_message = {"type": "close", "host": HOST, "session_name": "target",
                                "request_id": "original", "reason": "finished", "_auth_context": auth,
                                "expected_generation": actor[1], "defer_if_working": True}
            assert route_calls == ([] if outcome.startswith("authority_") else [(expected_message, True, True, actor)])
            assert await store.self_close_intents() == ([saved] if retained else [])
            if outcome in {"close.failed", "authority_retired", "unexpected"}:
                audit = await store.latest_close_audit(actor[0])
                assert audit["disposition"] == "refused" and audit["request_id"] == "original"
        finally:
            store.stop()

    asyncio.run(run())


def test_unknown_capture_keeps_direct_self_close_until_idle():
    async def run():
        tmux = ControlledTmux()
        store, sessions, server = await _build(tmux, "target")
        try:
            reconciler = SessionReconciler(sessions, Hosts(local_host=HOST))
            assert (await server._on_close(await _direct_request(store, "original")))["deferred"]
            pending, = await store.self_close_intents()
            tmux.capture_ok = False
            await reconciler.reconcile_once()
            assert await store.self_close_intents() == [pending]
            assert tmux.kills == 0
            tmux.capture_ok, tmux.text = True, "ready\n"
            await reconciler.reconcile_once()
            assert await store.self_close_intents() == []
            assert tmux.kills == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_settlement_compares_the_saved_request():
    async def run():
        store, _, server = await _build(WorkingTmux(), "target")
        try:
            assert (await server._on_close(await _direct_request(store, "first")))["deferred"]
            stale, = await store.self_close_intents()
            assert (await server._on_close(await _direct_request(store, "second")))["deferred"]
            current, = await store.self_close_intents()
            assert stale[0] == current[0] and stale[1] != current[1]
            await store.settle_self_close_intent(*stale, refusal="obsolete refusal")
            assert await store.self_close_intents() == [current]
            audit = await store.latest_close_audit(f"{HOST}:target")
            assert (audit["disposition"], audit["request_id"]) == ("deferred", "second")
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("self_reap", [False, True], ids=["operator-close", "self-reap"])
def test_operator_close_and_explicit_self_reap_keep_working_pane_policy(self_reap):
    async def run():
        tmux = WorkingTmux()
        store, _, server = await _build(tmux, "target")
        try:
            request = await _direct_request(store, "control")
            if self_reap:
                request["reap"] = True
            else:
                request["_auth_context"] = _operator()
            reply = await server._on_close(request)
            if self_reap:
                assert reply["type"] == "close.failed" and reply["reason"].startswith("reap_fenced:")
            else:
                assert reply["type"] == "close.ok"
            assert tmux.kills == (0 if self_reap else 1)
            assert await store.self_close_intents() == []
        finally:
            store.stop()

    asyncio.run(run())
