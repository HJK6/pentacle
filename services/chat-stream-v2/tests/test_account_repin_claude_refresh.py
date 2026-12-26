"""Exercise real Claude cache throttling through the supported host repin path."""
import asyncio
from functools import partial
from types import SimpleNamespace
from datetime import datetime, timezone

import pytest
import provider_account_host as host_module
from account_repin import _host_id
from provider_accounts import AccountError
from sessions import VerbError
from test_account_repin import host_journey
from test_account_rotation import NOW


async def throttled_journey(tmp_path, monkeypatch, *, stale_phase='before', identity_fault=None,
                            never_refresh=False, expire_wait=False, usage=None, turn=None):
    import provider_account_native as native
    store, runtime, host, old, request, calls, commands, logins, cell, pin = await host_journey(
        tmp_path, monkeypatch, provider='claude')
    wall = [float(NOW)]
    waits, collections, pauses = [], [], []
    identity = {'provider_id': 'native-repin', 'pool_id': 'pool-repin', 'auth_mode': 'subscription'}
    login = {'accountUuid': identity['provider_id'], 'organizationUuid': identity['pool_id']}
    cache = {'accountUuid': identity['provider_id'],
             'fetchedAtMs': (wall[0] - (30 if stale_phase == 'before' else 61)) * 1000,
             'utilization': {'five_hour': {'utilization': 1,
                 'resets_at': datetime.fromtimestamp(NOW + 18000, timezone.utc).isoformat()}}}
    def clock(): return wall[0]
    def sleep(seconds):
        waits.append(seconds)
        if expire_wait: raise AccountError('provider_timeout')
        assert 0 < seconds <= 61, 'refresh must keep the existing finite wait budget'
        wall[0] += seconds
    def collect(binding, environment):
        collections.append(clock())
        if not never_refresh and clock() - cache['fetchedAtMs'] / 1000 >= 60:
            cache['fetchedAtMs'] = clock() * 1000
        if identity_fault == 'before': login['accountUuid'] = 'different-account'
    original_run = host.run
    def run(argv, **kwargs):
        value = original_run(argv, **kwargs)
        if argv == ['/fixture/usage']:
            wall[0] += usage.get('seconds', 12)
            error = usage['answer'](len(collections))
            collections.append(clock())
            if error: return SimpleNamespace(returncode=1, stdout='', stderr='Claude usage unavailable: ' + error)
            if clock() - cache['fetchedAtMs'] / 1000 >= 60: cache['fetchedAtMs'] = clock() * 1000
        if 'Reply exactly OK' in argv:
            wall[0] += 1 if usage is None else 10
            if turn: return SimpleNamespace(returncode=1, stdout='', stderr=turn)
            if identity_fault == 'after': login['organizationUuid'] = 'different-pool'
        return value
    monkeypatch.setattr(native, 'time', SimpleNamespace(monotonic=clock, sleep=sleep))
    monkeypatch.setattr(native, 'claude_identity', lambda *args, **kwargs: dict(identity))
    monkeypatch.setattr(native, '_claude_cache', lambda binding: (cache, login))
    if usage is not None:
        # The real adapter call runs a fixture command. The cache is one second old, so the first reading waits too.
        host.config['claude_usage_command'] = ['/fixture/usage']
        collect = host._claude_usage
        cache['fetchedAtMs'] = (wall[0] - 1) * 1000
        def pause(seconds):
            pauses.append(seconds)
            wall[0] += seconds
        monkeypatch.setattr(host_module, 'time', SimpleNamespace(monotonic=clock, sleep=pause), raising=False)
        host.pauses = pauses
    def observe(binding, *, wait_for_refresh=False):
        return native.claude_observation(binding, collect_usage=collect, run=run,
                                         now=clock, wait_for_refresh=wait_for_refresh)
    # These are the real default constructor's two observation policies. Only
    # external identity/collector/clock IO is replaced; cache validation is real.
    host.observation = observe
    host._probe_observation = partial(observe, wait_for_refresh=True)
    host.run = run
    runtime.clock = clock
    return store, runtime, host, old, request, commands, waits, collections


@pytest.mark.parametrize('stale_phase', ['before', 'after'])
def test_claude_repin_waits_for_native_cache_before_and_after_its_one_turn(tmp_path, monkeypatch, stale_phase):
    async def run():
        store, runtime, host, old, request, commands, waits, collections = await throttled_journey(
            tmp_path, monkeypatch, stale_phase=stale_phase)
        try:
            result = await runtime.operation(request)
            assert result['result']['outcome'] == 'repinned'
            selected = host.registry.active('claude', old.alias, old.host)
            assert selected.home == old.home and selected.generation == 'successor'
            assert len(collections) == 2 and waits
            assert len([c for c in commands if 'Reply exactly OK' in c]) == 1
            assert all(seconds <= 61 for seconds in waits) and sum(waits) <= 122
        finally: store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('fault', ['before', 'after', 'never-refresh', 'timeout'])
def test_refresh_never_activates_an_unverified_or_timed_out_identity(tmp_path, monkeypatch, fault):
    async def run():
        store, runtime, host, old, request, commands, waits, collections = await throttled_journey(
            tmp_path, monkeypatch, identity_fault=fault if fault in {'before', 'after'} else None,
            never_refresh=fault == 'never-refresh', expire_wait=fault == 'timeout')
        try:
            with pytest.raises(VerbError): await runtime.operation(request)
            assert host.registry.active('claude', old.alias, old.host) == old
            assert host.registry._load()['generations'].get('host-a:claude:repin:successor') is None
            assert len([c for c in commands if 'Reply exactly OK' in c]) <= 1
        finally: store.stop()
    asyncio.run(run())


TOO_OFTEN = 'Claude /usage reported rate_limit'


def refuse(*queries):
    return lambda index: TOO_OFTEN if index in queries else None


def turns(commands): return len([c for c in commands if 'Reply exactly OK' in c])


@pytest.mark.parametrize('refused,pauses', [
    ((0,), [70]), ((1,), [70]), ((0, 2), [70, 70]), ((0, 1), [70, 90]), ((1, 2), [70, 90]),
], ids=['first-once', 'second-once', 'one-each', 'first-twice', 'second-twice'])
def test_a_move_asks_again_after_a_too_frequent_refusal(tmp_path, monkeypatch, refused, pauses):
    async def run():
        store, runtime, host, old, request, commands, waits, collections = await throttled_journey(
            tmp_path, monkeypatch, usage={'answer': refuse(*refused)})
        try:
            result = await runtime.operation(request)
            assert result['result']['outcome'] == 'repinned'
            assert host.registry.active('claude', old.alias, old.host).generation == 'successor'
            assert host.pauses == pauses and len(collections) == 2 + len(refused)
            assert turns(commands) == 1
            assert runtime.clock() - NOW < 385
        finally: store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('refused,seconds,pauses,queries,asked_turns', [
    ((0, 1, 2), 12, [70, 90], 3, 0),
    ((1, 2, 3), 12, [70, 90], 4, 1),
    ((0, 1, 3), 12, [70, 90], 4, 1),
    ((0, 1), 60, [70], 2, 0),
], ids=['first-always', 'second-always', 'no-time-for-second', 'no-time-for-first'])
def test_a_move_that_stays_refused_ends_as_before(tmp_path, monkeypatch, refused, seconds, pauses, queries, asked_turns):
    async def run():
        store, runtime, host, old, request, commands, waits, collections = await throttled_journey(
            tmp_path, monkeypatch, usage={'answer': refuse(*refused), 'seconds': seconds})
        try:
            with pytest.raises(VerbError, match='account_repin_execution_failed'): await runtime.operation(request)
            receipt = host._read_operation(_host_id(request))
            assert (receipt['state'], receipt['outcome']) == ('done', 'provider_quota_blocked')
            assert host.registry.active('claude', old.alias, old.host) == old
            assert host.pauses == pauses and len(collections) == queries
            assert turns(commands) == asked_turns
            assert runtime.clock() - NOW < 385
        finally: store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('error,turn,code', [
    ('Claude CLI is not logged in', None, 'provider_auth_failed'),
    ('Claude /usage could not refresh the named account', None, 'provider_rpc_failed'),
    ('Claude /usage did not produce a fresh named account cache sample within the timeout', None,
     'provider_transport_failed'),
    (None, 'API Error: 429 rate_limit_error', 'provider_quota_blocked'),
], ids=['login', 'refresh', 'timeout', 'test-turn-quota'])
def test_a_move_asks_only_once_after_any_other_refusal(tmp_path, monkeypatch, error, turn, code):
    async def run():
        store, runtime, host, old, request, commands, waits, collections = await throttled_journey(
            tmp_path, monkeypatch, usage={'answer': lambda index: error}, turn=turn)
        try:
            with pytest.raises(VerbError, match='account_repin_execution_failed'): await runtime.operation(request)
            assert host._read_operation(_host_id(request))['outcome'] == code
            assert host.registry.active('claude', old.alias, old.host) == old
            assert host.pauses == [] and len(collections) == 1
            assert turns(commands) == (1 if turn else 0)
        finally: store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('action', ['observe', 'observe-bound'])
def test_an_observation_outside_a_move_asks_only_once(tmp_path, monkeypatch, action):
    async def run():
        store, runtime, host, old, request, commands, waits, collections = await throttled_journey(
            tmp_path, monkeypatch, usage={'answer': refuse(0)})
        try:
            with pytest.raises(AccountError, match='^provider_quota_blocked$'):
                host.handle(action, provider='claude', alias=old.alias, expected_generation=old.generation,
                            operation_id='fixture-observe')
            assert host.pauses == [] and len(collections) == 1
        finally: store.stop()
    asyncio.run(run())


def test_a_codex_move_ends_at_once_when_its_quota_is_used_up(tmp_path, monkeypatch):
    async def run():
        store, runtime, host, old, request, calls, commands, logins, cell, pin = await host_journey(
            tmp_path, monkeypatch, provider='codex')
        asked, pauses = [], []
        def used_up(binding):
            asked.append(binding)
            raise AccountError('provider_quota_blocked')
        monkeypatch.setattr(host_module, 'time', SimpleNamespace(monotonic=lambda: 0., sleep=pauses.append), raising=False)
        host._probe_observation = used_up
        try:
            with pytest.raises(VerbError, match='account_repin_execution_failed'): await runtime.operation(request)
            assert host._read_operation(_host_id(request))['outcome'] == 'provider_quota_blocked'
            assert len(asked) == 1 and pauses == [] and turns(commands) == 0
        finally: store.stop()
    asyncio.run(run())
