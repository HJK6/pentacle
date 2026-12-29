"""Durable account choice crosses real schedule and spawn admission boundaries."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import uuid
from unittest.mock import AsyncMock

import pytest
import launch
from _shared.spawn_profiles import catalog
from account_runtime import AccountRuntime
from sessions import VerbError
from main import attach_spawnctl_reactions
from spawnctl import SpawnCtl
from store import Store
from window_schedule import WindowSchedule
from work_lane_link import link_specs
from provider_cli_fixtures import seed_pin
from test_account_rotation import binding
from test_codex_ssh_free_readiness import CodexTui, NativeUserProof
from test_provider_cli_pin import artifact_executor
from test_qa_dispatch_counter import state, LEAD, SPEC, TOKEN
from test_window_schedule_contract import FakeComms


async def cap_fixture_pool(runtime,*,pct=21,revision=0,provider="codex",blocked=False):
    from test_account_rotation import observation
    from test_account_pool_control import OPERATOR
    account=await runtime.run(lambda a:a.bound(binding('spare',host='localhost',provider=provider).key))
    now=runtime.clock();obs=observation(account)
    obs.update(observed_at=now)
    obs['windows']['weekly'].update(pct=pct,reset_at=now+1000)
    await runtime.record_observation(account,obs)
    if revision==0:
        await runtime.operation(dict(action='pool-control-set',provider=provider,pool_id=account.pool_id,
            expected_revision=0,operation_id='fixture-cap',blocked=blocked,stop_pct=21,window='weekly',
            reason='owned cap drill',authority_ref='fixture-order',_auth_context=OPERATOR))


@pytest.mark.parametrize('race',[False,True])
def test_current_pool_cap_refuses_real_spawn_at_selection_or_final_admit(tmp_path,race):
    async def run():
        store,runtime,pane,ctl,surface,message=await fixture(tmp_path)
        try:
            if race:
                choose=runtime.choose_launch
                async def crossed(**kwargs):
                    selected=await choose(**kwargs)
                    await cap_fixture_pool(runtime)
                    return selected
                runtime.choose_launch=crossed
            else: await cap_fixture_pool(runtime)
            with pytest.raises(VerbError) as refused:
                await ctl._spawn_guarded(message('spawn',spec_id=SPEC,provider='codex',account='spare',model='gpt-6.2-sol',effort='high',
                    initial_prompt='native user prompt',objective='Owned final-admission cap drill',idempotency_key='cap-race'), 'localhost')
            assert refused.value.code=='account_pool_cap_reached'
            assert pane.launches==0
            assert not [row for row in await store.list_sessions() if (row.get('account_binding') or {}).get('alias')=='spare']
        finally:
            for task in tuple(ctl._background_spawns): task.cancel()
            await asyncio.gather(*tuple(ctl._background_spawns),return_exceptions=True)
            store.stop()
    asyncio.run(run())


def test_admitted_spawn_replay_at_cap_keeps_one_process_and_original_receipt(tmp_path):
    async def run():
        store,runtime,pane,ctl,surface,message=await fixture(tmp_path)
        try:
            msg=message('spawn',spec_id=SPEC,provider='codex',account='spare',model='gpt-6.2-sol',effort='high',
                initial_prompt='native user prompt',objective='Owned receipt replay',idempotency_key='cap-replay')
            first=await ctl._spawn_guarded(dict(msg),'localhost')
            await cap_fixture_pool(runtime)
            replay=await ctl._spawn_guarded(dict(msg),'localhost')
            assert first['stream_id']==replay['stream_id'] and pane.launches==1
        finally:
            for task in tuple(ctl._background_spawns): task.cancel()
            await asyncio.gather(*tuple(ctl._background_spawns),return_exceptions=True)
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('recurring',[False,True])
@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("blocked", [False, True], ids=["ceiling", "blocked"])
def test_schedule_materialized_before_cap_checks_current_control_at_fire(tmp_path,recurring,provider,blocked):
    async def run():
        store,runtime,pane,ctl,surface,message=await fixture(tmp_path, provider=provider)
        try:
            model, effort = catalog()["profiles"]["desktop_manual"][provider]
            template=dict(provider=provider,account='spare',model=model,effort=effort,
                spec_ids=[SPEC],initial_prompt='native user prompt',objective='Owned scheduled cap drill')
            if recurring:
                created=await surface.recurring_create(message('schedule.recurring.create',name='owned-rule',every='daily',
                    at_time='00:00',timezone='UTC',parent='none',target_host='localhost',**template))
                materialized=await surface.recurring_run(message('schedule.recurring.run',recurring_id=created['recurring']['recurring_id']))
                schedule_id=materialized['schedule_id']
                await surface.recurring_pause(message('schedule.recurring.pause',recurring_id=created['recurring']['recurring_id']))
            else:
                created=await surface.schedule_insert(message('schedule.insert',fires_at_utc=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),
                    target_host='localhost',**template))
                schedule_id=created['schedule']['schedule_id']
            pending=await surface.schedule_insert(message('schedule.insert',fires_at_utc=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),target_host='localhost',**template))
            await cap_fixture_pool(runtime, provider=provider, blocked=blocked)
            with pytest.raises(VerbError) as refused: await surface._fire_schedule(schedule_id)
            code = "account_pool_blocked" if blocked else "account_pool_cap_reached"
            assert code in {refused.value.code, refused.value.extra.get('spawn',{}).get('error_code')}
            assert pane.launches==0
            assert not [row for row in await store.list_sessions() if (row.get('account_binding') or {}).get('alias')=='spare']
            cancelled=await surface.schedule_cancel(message('schedule.cancel',schedule_id=pending['schedule']['schedule_id']))
            assert cancelled['type']=='schedule.cancel.ok'
        finally:
            for task in tuple(ctl._background_spawns): task.cancel()
            await asyncio.gather(*tuple(ctl._background_spawns),return_exceptions=True)
            store.stop()
    asyncio.run(run())


async def fixture(tmp_path, *, provider="codex", aliases=("primary", "spare"), launch_alias="spare"):
    store, sessions, _, comms, _, server = await state(tmp_path/'state.db')
    from test_window_schedule_contract import spec_tree
    class Catalog:
        memory_root = spec_tree(tmp_path, SPEC)
        def read_spec_status(self, value):
            assert value == SPEC
            return 'in_progress'
        def resolution_for(self, value):
            return 'resolved' if value == SPEC else 'zero_matches'
        def canonical_spec_identity(self, value):
            return value if value == SPEC else None
    class Pane(CodexTui):
        launches = 0
        async def new_session(self, *args, **kwargs):
            self.launches += 1
            await super().new_session(*args, **kwargs)
        async def pretrust_codex_cwd(self, path, **kwargs):
            assert kwargs['code_home'] == str(tmp_path/launch_alias)
    pane = Pane()
    ctl = SpawnCtl(store, sessions, tmux=pane, specs=Catalog(),
        machine=launch.local_machine('localhost', cwd=str(tmp_path), codex_bin='/bin/echo'),
        submission_proof=NativeUserProof())
    attach_spawnctl_reactions(ctl)
    runtime = AccountRuntime(store, sessions, policy={'enabled': True})
    runtime.attach(server, ctl, comms)
    await link_specs(store, SPEC)
    await store.update_session('localhost', 'lead', spec_ids=[SPEC], qualified_spec_ids=[SPEC],
        spec_binding_provenance=[{'spec_id': SPEC, 'provenance': 'spawn_explicit',
            'granting_principal': 'operator', 'granted_at': '2026-11-06T00:00:00Z'}])
    await sessions.refresh()
    for alias in aliases:
        await runtime.run(lambda a, alias=alias: a.register(replace(
            binding(alias, host='localhost', provider=provider), home=str(tmp_path/alias))))
    await runtime.run(lambda a: a.set_default(host='localhost', provider=provider, alias='primary'))
    await seed_pin(runtime)
    await artifact_executor(runtime)
    owner = await store.fetch_session('localhost', 'lead')
    auth = {'token_verified': True, 'stream_id': LEAD,
            'session_generation': owner['session_generation']}
    def message(verb, **values):
        return {'type': verb, 'request_id': str(uuid.uuid4()), 'from_stream_id': LEAD,
                'stream_token': TOKEN, '_auth_context': auth, **values}
    surface = WindowSchedule(store, sessions, FakeComms(), ctl, local_host='localhost')
    surface.mark_store_ready()
    return store, runtime, pane, ctl, surface, message


@pytest.mark.parametrize('recurring', [False, True])
@pytest.mark.parametrize('drift', ['generation', 'owner', 'unavailable'])
def test_explicit_schedule_survives_restart_and_refuses_drift(tmp_path, recurring, drift):
    async def run():
        store, runtime, pane, ctl, surface, message = await fixture(tmp_path)
        try:
            template = {'provider': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high',
                'account': 'spare', 'spec_ids': [SPEC], 'objective': 'Exercise retained account',
                'initial_prompt': 'native user prompt'}
            if recurring:
                created = await surface.recurring_create(message('schedule.recurring.create',
                    name='account-rule', every='daily', at_time='00:00', timezone='UTC',
                    parent='none', target_host='localhost', **template))
                materialized = await surface.recurring_run(message('schedule.recurring.run',
                    recurring_id=created['recurring']['recurring_id']))
                schedule_id = materialized['schedule_id']
            else:
                created = await surface.schedule_insert(message('schedule.insert',
                    fires_at_utc=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),
                    target_host='localhost', **template))
                schedule_id = created['schedule']['schedule_id']
            store.stop()
            store = Store(str(tmp_path/'state.db'))
            store.set_spec_identity_resolver(lambda value: value if value == SPEC else None)
            store.start()
            runtime.store = runtime.sessions.store = ctl.store = store
            await runtime.sessions.refresh()
            # The scheduler is reconstructed from its durable row, with a different default.
            await runtime.run(lambda a: a.set_default(host='localhost', provider='codex', alias='spare'))
            await runtime.run(lambda a: a.set_default(host='localhost', provider='codex', alias='primary'))
            if drift == 'generation':
                await runtime.run(lambda a: a.register(replace(binding('spare', host='localhost'),
                    generation='login-two', home=str(tmp_path/'spare'))))
            elif drift == 'owner':
                await store.open_session('localhost', 'lead', session_generation='replacement-owner')
            else:
                await runtime.run(lambda a: a.failure(binding('spare', host='localhost').key,
                    'auth', now=2000000000))
            restarted = WindowSchedule(store, runtime.sessions, FakeComms(), ctl, local_host='localhost')
            restarted.mark_store_ready()
            if drift == 'generation':
                await restarted._fire_schedule(schedule_id)
            else:
                with pytest.raises(VerbError) as refused:
                    await restarted._fire_schedule(schedule_id)
                assert refused.value.extra['spawn']['error_code'] == (
                    'stale_owner_generation' if drift == 'owner' else 'account_unavailable')
            row = await store.submit(lambda c: dict(c.execute(
                'SELECT * FROM v2_schedules WHERE schedule_id=?', (schedule_id,)).fetchone()))
            assert row['account'] == 'spare'
            children = [r for r in await store.list_sessions() if (r.get('account_binding') or {}).get('alias') == 'spare']
            if drift == 'generation':
                assert pane.launches == 1, row
                assert len(children) == 1
                assert children[0]['account_binding']['generation'] == 'login-two'
            else:
                assert pane.launches == 0, row
                assert not children
            assert (await runtime.run(lambda a: a.defaults()))[0]['alias'] == 'primary'
        finally:
            for task in tuple(ctl._background_spawns): task.cancel()
            await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("pct", [0, 21])
def test_spawn_checks_cap_while_lane_detail_holds_feature_reader(tmp_path, monkeypatch, pct):
    from contextlib import contextmanager
    import threading
    import store_work_lanes

    async def run():
        store, runtime, pane, ctl, _, message = await fixture(tmp_path)
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        transaction = store_work_lanes.hue_transaction

        @contextmanager
        def hold(conn, **kwargs):
            with transaction(conn, **kwargs):
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)
                yield

        lane = None
        try:
            await cap_fixture_pool(runtime, pct=pct)
            with monkeypatch.context() as patch:
                patch.setattr(store_work_lanes, "hue_transaction", hold)
                lane = asyncio.create_task(store.get_work_lane("fixture", read=True, with_updates=True))
                await asyncio.wait_for(entered.wait(), 3)
            request = message("spawn", spec_id=SPEC, provider="codex", account="spare",
                              model="gpt-6.2-sol", effort="high", initial_prompt="native user prompt",
                              objective="Check admission during lane read", idempotency_key="lane-busy")
            if pct == 21:
                with pytest.raises(VerbError) as refused:
                    await asyncio.wait_for(ctl.spawn(request, "localhost"), 4)
                assert refused.value.code == "account_pool_cap_reached"
                assert not pane.launches
            else:
                first = await asyncio.wait_for(ctl.spawn(dict(request), "localhost"), 4)
                replay = await asyncio.wait_for(ctl.spawn(dict(request), "localhost"), 4)
                assert first["stream_id"] == replay["stream_id"] and pane.launches == 1
            assert not lane.done()
        finally:
            release.set()
            if lane is not None:
                await lane
            await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("pct", [21, 0], ids=["capped", "late-eligible"])
def test_slow_capped_spawn_does_not_block_hello_or_stats(tmp_path, monkeypatch, pct):
    import json
    import threading

    from test_host_stats_greeting_stall import Socket, _loads, _sample, _until

    async def run():
        store, runtime, pane, ctl, _, message = await fixture(tmp_path)
        server = runtime.server
        peer, other, existing = Socket("seat"), Socket("new"), Socket("subscriber")
        existing.remote_address = ("192.0.2.20", 54321)
        authenticated = json.dumps({"type": "hello", "stream_token": TOKEN, "from_stream_id": LEAD})
        entered, resume = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        decide = runtime._pool_decision

        def slow_decision(*args):
            loop.call_soon_threadsafe(entered.set)
            if not resume.wait(10):
                raise AssertionError("pool decision was never released")
            return decide(*args)

        tasks = []
        try:
            await cap_fixture_pool(runtime, pct=pct)
            # A remote subscriber forces a fresh token check on the merge too.
            server._register_client(existing)
            await server._serve(existing, authenticated)
            assert existing in server._host_stats_clients
            monkeypatch.setattr(ctl.hooks, "on_spawn_refused", AsyncMock())
            monkeypatch.setattr(runtime, "record_spawn_refusal", AsyncMock())
            monkeypatch.setattr(runtime, "_pool_decision", slow_decision)
            request = message(
                "spawn", spec_id=SPEC, provider="codex", account="spare", model="gpt-6.2-sol",
                effort="high", initial_prompt="native user prompt", objective="Capped launch",
                idempotency_key="slow-cap")
            spawn = asyncio.create_task(ctl.spawn(dict(request), "localhost"))
            tasks.append(spawn)
            await asyncio.wait_for(entered.wait(), 3)
            for socket in (peer, other):
                server._register_client(socket)
            hello = asyncio.create_task(server._serve(peer, authenticated))
            tasks.append(hello)
            await asyncio.sleep(0)  # let the token-authenticated greeting enter dispatch
            merge = asyncio.create_task(server.merge_host_stats("test-node", _sample(2.0)))
            connect = asyncio.create_task(server._serve(other, json.dumps({"type": "hello"})))
            tasks.extend((merge, connect))
            _, pending = await asyncio.wait((hello, merge, connect), timeout=0.75)
            assert not pending, (server._host_stats_order_holder, [t.done() for t in tasks])
            await asyncio.gather(hello, merge, connect)
            await asyncio.wait_for(_until(lambda: _loads(existing)[-1:] == [2.0]), 1)
            assert not spawn.done()
            assert server._client_authenticated_streams[peer] == LEAD
            for socket in (peer, other):
                assert [f["type"] for f in socket.sent[:3]] == ["hello", "snapshot", "hosts.stats"]
            with pytest.raises(VerbError) as refused:
                await asyncio.wait_for(asyncio.shield(spawn), 2)
            assert refused.value.code == "account_pool_busy"
            assert refused.value.extra == {"retryable": True, "action_committed": False}
            ctl.hooks.on_spawn_refused.assert_not_awaited()
            runtime.record_spawn_refusal.assert_not_awaited()
            assert not pane.launches
            resume.set()
            await store.read_admission(lambda conn: None)  # drain the late decision
            assert not pane.launches
            if pct == 0:
                retry = await ctl.spawn(dict(request), "localhost")
                assert retry["type"] == "spawn.ok"
                assert pane.launches == 1
        finally:
            resume.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
            for socket in (peer, other, existing):
                server._unregister_client(socket)
            store.stop()

    asyncio.run(run())


def test_capped_advisor_attempt_keeps_covered_spawn_pending(tmp_path, caplog):
    _covered_spawn(tmp_path, caplog, busy=False)


def test_busy_advisor_check_keeps_same_attempt_until_real_cap_decision(tmp_path, caplog):
    _covered_spawn(tmp_path, caplog, busy=True)


def _covered_spawn(tmp_path, caplog, *, busy):
    import json
    from types import SimpleNamespace

    from advisor_sessions import KINDS_KEY, SHAPE_KEY
    from assistant_composite import AssistantComposite, AssistantCompositeConfig

    async def run():
        store, runtime, pane, ctl, _, _ = await fixture(tmp_path)
        server = runtime.server
        rulings = server.lane_rulings
        try:
            await cap_fixture_pool(runtime)
            owner = await store.fetch_session("localhost", "lead")
            server.spawnctl, server.local_host = ctl, "localhost"
            server.assistant_composite = AssistantComposite(store, config=AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "localhost:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": LEAD,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": owner["session_generation"],
            }))
            server.comms = SimpleNamespace(guidelines=SimpleNamespace(load=lambda role: ("id", "Review this.")))
            await store.put(KINDS_KEY, json.dumps(["spawn"]))
            await store.put(SHAPE_KEY, json.dumps({
                "provider": "codex", "account": "spare", "model": "gpt-6.2-sol", "effort": "high"}))
            row = await rulings._create(
                action="spawn", key="covered", intent={"objective": "Review changes"}, requester=LEAD,
                requester_generation=owner["session_generation"], binding=await rulings.request_binding("spawn"),
                target="localhost:requested", target_generation="", covered=True)
            advisors = rulings.advisor_sessions
            if busy:
                from store import StoreReadBusy
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(store, "read_admission", AsyncMock(side_effect=StoreReadBusy("full")))
                    await advisors.tick()
                    await asyncio.wait_for(asyncio.gather(*advisors.tasks.values()), 2)
                    await advisors.tick()
                    assert not advisors.tasks
                    assert await store.submit(lambda c: [tuple(r) for r in c.execute(
                        "SELECT end_reason, failed FROM v2_advisor_sessions")]) == [(None, 0)]
            await advisors.tick()
            assert len(advisors.tasks) == 1
            await asyncio.wait_for(asyncio.gather(*advisors.tasks.values()), 2)
            # A cap refusal is terminal for the advisor, not the covered request.
            for _ in range(2):
                await advisors.tick()
                assert not advisors.tasks
            rid = row["ruling_request_id"]
            assert (await rulings._fetch(rid))["state"] == "pending"
            attempts = await store.submit(lambda c: [tuple(r) for r in c.execute(
                "SELECT end_reason, failed FROM v2_advisor_sessions WHERE ruling_request_id=?", (rid,))])
            assert attempts == [("admission_denied:account_pool_cap_reached", 1)]
            assert not [r for r in caplog.records if r.name == "advisor_sessions" and r.exc_info]
            notices = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE notice_id LIKE ?",
                (f"advisor-session-failed:{rid}:%",)).fetchone()[0])
            assert notices == 1
            assert not advisors.tasks and not pane.launches
            assert not await store.reservations(include_expired=True)
        finally:
            await rulings.stop()
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("snapshot", [False, True])
def test_slow_writer_with_remote_token_subscriber_does_not_block_new_greeting(tmp_path, monkeypatch, snapshot):
    import json
    import threading

    from test_host_stats_greeting_stall import Socket, _loads, _sample, _until

    async def run():
        store, runtime, *_ = await fixture(tmp_path)
        server = runtime.server
        remote, new = Socket("remote-seat"), Socket("new")
        remote.remote_address = ("192.0.2.20", 54321)
        resume = threading.Event()
        started, checking = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        tasks = []
        try:
            for socket in (remote, new):
                server._register_client(socket)
            await server._serve(remote, json.dumps({
                "type": "hello", "stream_token": TOKEN, "from_stream_id": LEAD}))
            assert server._client_authenticated_streams[remote] == LEAD
            assert remote in server._host_stats_clients
            token_state = store.stream_token_state

            async def trace_check(*args, **kwargs):
                checking.set()
                return await token_state(*args, **kwargs)

            def slow(conn):
                loop.call_soon_threadsafe(started.set)
                resume.wait(10)

            monkeypatch.setattr(store, "stream_token_state", trace_check)
            tasks.append(asyncio.create_task(store.submit(slow)))
            await asyncio.wait_for(started.wait(), 3)
            merge = asyncio.create_task(server.merge_host_stats("test-node", _sample(2.0)))
            tasks.append(merge)
            await asyncio.wait_for(checking.wait(), 3)
            later = asyncio.create_task(server.merge_host_stats("test-node", _sample(3.0)))
            connect = asyncio.create_task(server._serve(new, json.dumps({
                "type": "hello", "subscribe": {"snapshot": snapshot}})))
            tasks.extend((later, connect))
            _, pending = await asyncio.wait((connect,), timeout=0.75)
            assert not pending, ("new greeting stalled", server._host_stats_order_holder)
            await connect
            assert not merge.done() and not later.done()
            assert _loads(new) == [2.0]
            assert 2.0 not in _loads(remote)
            resume.set()
            await asyncio.gather(*tasks)
            await asyncio.wait_for(_until(lambda: _loads(new)[-1:] == _loads(remote)[-1:] == [3.0]), 1)
            assert _loads(new) == [2.0, 3.0]
            assert _loads(remote) == sorted(_loads(remote))
        finally:
            resume.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            for socket in (remote, new):
                server._unregister_client(socket)
            store.stop()

    asyncio.run(run())
