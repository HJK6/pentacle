"""Rollback restoration must launch and close without any inference input."""
import json
from types import SimpleNamespace

import pytest

from deploy import coordinated as c


@pytest.mark.parametrize("binding_count", [1, 5])
def test_zero_input_verifier_raw_rpc_and_owned_close(tmp_path, monkeypatch, binding_count):
    from contextlib import contextmanager
    from deploy import restoration
    from _shared.spawn_profiles import catalog
    wire = []; closed = []; owned = []; prepared = []
    bindings = [{'host':h,'provider':p,'alias':a,'generation':'login-one','enabled':True}
        for h,p,a in [('fixture','claude','primary'),('fixture','codex','primary'),
                      ('peer','claude','primary'),('peer','codex','primary'),('peer','codex','secondary')]][:binding_count]
    row = {}
    def rpc(payload, prefix):
        wire.append(dict(payload))
        assert not set(payload) & {'initial_prompt','initial_prompt_blob','brief','role','text'}
        assert payload['type'] not in {'send','resume'}
        if prefix == 'spawn_catalog_get': return catalog()
        if prefix == 'account': return {'type':'account.ok','accounts':bindings}
        if prefix == 'spawn':
            binding = next(b for b in bindings if all(b[k] == payload[k] for k in ('host','provider')) and b['alias']==payload['account'])
            row.update(stream_id=payload['host']+':'+payload['session_name'], session_generation='runtime-one',
                       account_binding=binding, host=payload['host'], session_name=payload['session_name'], bootstrap_state='ready')
            return dict(row)
        if prefix == 'list_sessions': return {'type':'list_sessions.ok','active':[dict(row)]}
        raise AssertionError(prefix)
    @contextmanager
    def connection(*args, **kwargs):
        def register(payload, result): owned.append(result['stream_id'])
        register.prepare_owned_spawn = lambda payload: prepared.append(dict(payload))
        yield rpc, lambda sid: None, lambda *a: pytest.fail('waited for model response'), register, closed.append
    monkeypatch.setattr(restoration, '_operator_connection', connection)
    result = restoration.verify_no_input(bindings, tmp_path/'owned')
    assert result['outcome'] == 'passed'
    assert len(result['cells']) == binding_count and all(c['session_generation']=='runtime-one' for c in result['cells'])
    assert prepared and closed == owned and len(closed) == binding_count
    assert [p['type'] for p in wire].count('spawn') == binding_count


@pytest.mark.parametrize('failure', ['account','readiness','binding','cleanup'])
def test_no_input_wire_failure_is_not_accepted_and_owned_close_runs(tmp_path, monkeypatch, failure):
    from contextlib import contextmanager
    from deploy import restoration
    from _shared.spawn_profiles import catalog
    binding = {'host':'fixture','provider':'claude','alias':'primary','generation':'one','enabled':True}
    closed=[]; requests=[]; row={}
    def rpc(payload, prefix):
        requests.append(payload)
        if prefix=='spawn_catalog_get': return catalog()
        if prefix=='account': return {'accounts':[dict(binding,generation='wrong') if failure=='account' else binding]}
        if prefix=='spawn':
            row.update(stream_id=payload['host']+':'+payload['session_name'],session_generation='fresh',
                bootstrap_state='ready',account_binding=binding)
            return dict(row)
        if prefix=='list_sessions':
            if failure=='binding': row['account_binding']=dict(binding,generation='wrong')
            return {'active':[row]}
        raise AssertionError(prefix)
    @contextmanager
    def connection(*a,**k):
        def register(*a): pass
        register.prepare_owned_spawn=lambda payload:None
        def ready(*a):
            if failure=='readiness': raise RuntimeError('not ready')
        def close(stream):
            closed.append(stream)
            if failure=='cleanup': raise RuntimeError('cleanup failed')
        yield rpc,ready,lambda *a:pytest.fail('inference'),register,close
    monkeypatch.setattr(restoration,'_operator_connection',connection)
    with pytest.raises((c.Invalid,RuntimeError)):
        restoration.verify_no_input([binding],tmp_path/'owned')
    assert len(closed)==(0 if failure=='account' else 1)
    assert not any(r['type'] in {'send','resume'} or 'initial_prompt' in r for r in requests)


def test_old_receipt_cannot_be_reinterpreted_under_new_policy(tmp_path):
    path=tmp_path/'receipt.json'
    c.atomic_json(path,c.seal_receipt({'schema':'pentacle.coordinated-deploy.receipt.v1'}))
    with pytest.raises(c.Invalid,match='invalid sealed'):
        c.load_receipt(path)


@pytest.mark.parametrize('damage',['sha','health','runtime','binding','version','missing_cell'])
def test_prior_requires_matching_production_qualification(damage):
    from deploy.restoration import qualified_prior
    binding={'host':'fixture','provider':'claude','alias':'primary','generation':'one',
             'executable_sha256':'1'*64,'version':'1.0'}
    stamp={'sha':'a'*40,'daemon_runtime_readback':{'sha':'a'*40},
           'daemon_boot_readback':{'outcome':'observed'},
           'fleet_smoke':{'outcome':'passed','cells':[
               {'host':'fixture','provider':'claude','prompt_mode':m,'outcome':'passed','account_binding':dict(binding)}
               for m in ('prompted','promptless')]}}
    assert qualified_prior(stamp,'a'*40,[binding])['sha']=='a'*40
    if damage=='sha': stamp['sha']='b'*40
    if damage=='health': stamp['fleet_smoke']['outcome']='failed'
    if damage=='runtime': stamp['daemon_runtime_readback']['sha']='b'*40
    if damage=='binding': stamp['fleet_smoke']['cells'][0]['account_binding']['generation']='other'
    if damage=='version': stamp['fleet_smoke']['cells'][0]['account_binding']['version']='other'
    if damage=='missing_cell': stamp['fleet_smoke']['cells'].pop()
    with pytest.raises(c.Invalid): qualified_prior(stamp,'a'*40,[binding])


@pytest.mark.parametrize('replaced_generation', [False, True])
def test_no_input_retry_cleans_persisted_owned_probe_before_new_spawn(tmp_path,monkeypatch,replaced_generation):
    from contextlib import contextmanager
    from deploy import restoration
    from _shared.spawn_profiles import catalog
    binding={'host':'fixture','provider':'claude','alias':'primary','generation':'one','enabled':True}
    rows={};events=[];fail_close=[True]
    @contextmanager
    def connection(url,token,timeout,registry):
        registry.configure_runtime({'capabilities':{'close_expected_generation':True}})
        def rpc(payload,prefix):
            if prefix=='spawn_catalog_get':return catalog()
            if prefix=='account':return {'accounts':[binding]}
            if prefix=='list_sessions':return {'active':list(rows.values())}
            if prefix=='spawn':
                sid='fixture:'+payload['session_name'];events.append(('spawn',sid))
                rows[sid]={'stream_id':sid,'session_generation':sid+'-generation','bootstrap_state':'ready',
                    'account_binding':binding,'host':'fixture','session_name':payload['session_name']}
                return rows[sid]
            raise AssertionError(prefix)
        def register(payload,result):registry.register_spawn(payload,result,rows[result['stream_id']])
        register.prepare_owned_spawn=registry.prepare_spawn
        def close(sid):
            events.append(('close',sid))
            if fail_close[0]:fail_close[0]=False;raise RuntimeError('temporary close failure')
            def send(payload):
                rows.pop('fixture:'+payload['session_name'],None)
                return {'type':'close.ok'}
            registry.close(sid,inventory=lambda deadline:list(rows.values()),send_close=send,
                wait_gone=lambda owned,deadline:owned.stream_id not in rows,timeout=1)
        yield rpc,lambda sid:None,lambda *a:pytest.fail('inference'),register,close
    monkeypatch.setattr(restoration,'_operator_connection',connection)
    with pytest.raises(RuntimeError,match='temporary close'):
        restoration.verify_no_input([binding],tmp_path/'owned')
    old=next(iter(rows))
    assert json.loads((tmp_path/'owned.0.json').read_text())['owned']
    if replaced_generation:
        from tools.live_window import OwnershipError
        rows[old]['session_generation'] = 'replacement'
        with pytest.raises(OwnershipError, match='generation changed'):
            restoration.verify_no_input([binding],tmp_path/'owned')
        assert list(rows) == [old] and [e for e in events if e[0]=='spawn'] == [('spawn',old)]
        assert json.loads((tmp_path/'owned.0.json').read_text())['owned'][0]['session_generation'] != 'replacement'
        return
    result=restoration.verify_no_input([binding],tmp_path/'owned')
    assert result['outcome']=='passed' and rows=={}, 'retry must not orphan its earlier owned probe'
    assert events[2]==('close',old), 'recover ownership and close before another spawn'


@pytest.mark.parametrize('failure', ['reply_lost', 'missing_stream', 'registration'])
def test_no_input_recovers_committed_spawn_without_second_probe(tmp_path, monkeypatch, failure):
    # QA's lost-reply repro: mocked wire, real persisted registry and close fence.
    from contextlib import contextmanager
    from deploy import restoration
    from _shared.spawn_profiles import catalog
    binding = {'host':'fixture', 'provider':'claude', 'alias':'primary', 'generation':'one', 'enabled':True}
    rows = {}; events = []; fail_once = [True]; unavailable = [False]
    @contextmanager
    def connection(url, token, timeout, registry):
        registry.configure_runtime({'capabilities':{'close_expected_generation':True}})
        def rpc(payload, prefix):
            assert not set(payload) & {'initial_prompt', 'initial_prompt_blob', 'brief', 'role', 'text'}
            if prefix == 'spawn_catalog_get': return catalog()
            if prefix == 'account': return {'accounts':[binding]}
            if prefix == 'list_sessions':
                if unavailable[0]: raise ConnectionError('inventory unavailable')
                return {'active':list(rows.values())}
            if prefix == 'spawn':
                sid = 'fixture:' + payload['session_name']
                events.append(('spawn', sid))
                rows[sid] = {'stream_id':sid, 'session_generation':sid+'-generation',
                    'bootstrap_state':'ready', 'account_binding':binding,
                    'host':'fixture', 'session_name':payload['session_name']}
                if fail_once[0] and failure != 'registration':
                    fail_once[0] = False
                    if failure == 'reply_lost': raise TimeoutError('spawn committed, response lost')
                    return {}  # The committed stream must also survive an invalid reply.
                return dict(rows[sid])
            raise AssertionError(prefix)
        def register(payload, result):
            if unavailable[0]: raise ConnectionError('inventory unavailable')
            if fail_once[0] and failure == 'registration':
                fail_once[0] = False
                raise RuntimeError('registration failed after commit')
            registry.register_spawn(payload, result, rows[result['stream_id']])
        register.prepare_owned_spawn = registry.prepare_spawn
        def close(sid):
            events.append(('close', sid))
            def send(payload):
                assert payload['expected_generation'] == rows[sid]['session_generation']
                rows.pop(sid)
                return {'type':'close.ok'}
            registry.close(sid, inventory=lambda deadline:list(rows.values()), send_close=send,
                wait_gone=lambda owned, deadline:owned.stream_id not in rows, timeout=1)
        yield rpc, lambda sid:None, lambda *a:pytest.fail('inference'), register, close
    monkeypatch.setattr(restoration, '_operator_connection', connection)
    state = tmp_path/'owned'
    with pytest.raises((TimeoutError, c.Invalid, RuntimeError)):
        restoration.verify_no_input([binding], state)
    original = next(iter(rows))
    # A failed recovery must retain the original request, never launch again.
    unavailable[0] = True
    with pytest.raises(ConnectionError, match='inventory unavailable'):
        restoration.verify_no_input([binding], state)
    assert events == [('spawn', original)]
    unavailable[0] = False
    result = restoration.verify_no_input([binding], state)
    assert result['outcome'] == 'passed' and result['cells'][0]['cleanup'] == 'passed'
    assert result['cells'][0]['stream_id'] == original
    assert rows == {} and events == [('spawn', original), ('close', original)]
    assert json.loads((tmp_path/'owned.0.json').read_text())['owned'] == []


def _satellite_restoration(tmp_path, monkeypatch, refusals, error='satellite_not_current'):
    """Fake wire whose first `refusals` spawns are refused, then admitted."""
    from contextlib import contextmanager
    from deploy import restoration
    from _shared.spawn_profiles import catalog
    binding = {'host':'peer','provider':'claude','alias':'primary','generation':'one','enabled':True}
    spawns=[]; closed=[]; owned=[]; sleeps=[]; row={}
    def rpc(payload, prefix):
        if prefix=='spawn_catalog_get': return catalog()
        if prefix=='account': return {'accounts':[binding]}
        if prefix=='spawn':
            spawns.append(dict(payload))
            if len(spawns) <= refusals:
                raise RuntimeError(str({'type':'spawn.error','error_code':'provider_cli_verification_unavailable',
                    'error':'provider_cli_verification_unavailable','host':'peer','reason':error,
                    'provider':'claude','account':'primary','request_id':payload['request_id']}))
            row.update(stream_id=payload['host']+':'+payload['session_name'],session_generation='fresh',
                       bootstrap_state='ready',account_binding=binding)
            return dict(row)
        if prefix=='list_sessions': return {'active':[row]}
        raise AssertionError(prefix)
    @contextmanager
    def connection(*a,**k):
        def register(payload, result): owned.append(result['stream_id'])
        register.prepare_owned_spawn=lambda payload:None
        yield rpc,lambda sid:None,lambda *a:pytest.fail('inference'),register,closed.append
    clock=[0.0]
    def sleep(seconds): sleeps.append(seconds); clock[0]+=seconds
    monkeypatch.setattr(restoration,'_operator_connection',connection)
    monkeypatch.setattr(restoration,'time',SimpleNamespace(sleep=sleep,monotonic=lambda: clock[0]),raising=False)
    return restoration, binding, spawns, closed, owned, sleeps


def test_restoration_waits_for_satellite_current_with_fresh_keys(tmp_path, monkeypatch):
    restoration, binding, spawns, closed, owned, sleeps = _satellite_restoration(tmp_path, monkeypatch, refusals=3)
    result = restoration.verify_no_input([binding], tmp_path/'owned')
    assert result['outcome']=='passed'
    assert len(spawns)==4 and len({s['idempotency_key'] for s in spawns})==4
    assert len({s['session_name'] for s in spawns})==4 and len({s['request_id'] for s in spawns})==4
    assert sleeps==[restoration.SATELLITE_BACKOFF_SECONDS]*3
    waits=result['cells'][0]['satellite_waits']
    assert [w['attempt'] for w in waits]==[1,2,3] and all(w['reason']=='satellite_not_current' for w in waits)
    assert owned==closed==[spawns[-1]['host']+':'+spawns[-1]['session_name']]
    assert json.loads((tmp_path/'owned.0.spawn.json').read_text())=={'spawn':None}


def test_restoration_satellite_wait_is_bounded(tmp_path, monkeypatch):
    restoration, binding, spawns, closed, owned, sleeps = _satellite_restoration(tmp_path, monkeypatch, refusals=10**6)
    with pytest.raises(RuntimeError, match='satellite_not_current') as info:
        restoration.verify_no_input([binding], tmp_path/'owned')
    assert sum(sleeps) <= restoration.SATELLITE_WAIT_SECONDS
    assert len(spawns)==len(sleeps)+1 and len(info.value.satellite_waits)==len(spawns)
    assert closed==owned==[]
    assert json.loads((tmp_path/'owned.0.spawn.json').read_text())=={'spawn':None}


@pytest.mark.parametrize('error', ['pin_mismatch','offline'])
def test_restoration_other_refusals_stay_immediate(tmp_path, monkeypatch, error):
    restoration, binding, spawns, closed, owned, sleeps = _satellite_restoration(tmp_path, monkeypatch, refusals=1, error=error)
    with pytest.raises(RuntimeError, match=error):
        restoration.verify_no_input([binding], tmp_path/'owned')
    assert len(spawns)==1 and sleeps==[]
