"""Advisory holds are transactional, bounded and authenticated."""
import asyncio
from datetime import datetime, timezone, timedelta
import pytest
from coordination_holds import Holds, initialize
from test_assistant_owed import run, auth

OP = {'operator_authenticated': True, 'operator_principal': 'operator:test'}

def expiry(seconds=60):
    return (datetime.now(timezone.utc)+timedelta(seconds=seconds)).isoformat()


def test_lifecycle_and_authority(tmp_path):
    async def body(h):
        holds=Holds(h.store,h.composite)
        await h.store.submit(initialize)
        call=lambda action, args={}, who=OP: holds.request(action,args,who)
        await h.store.open_session('host','worker',provider='claude',pane_pid='4243')
        for value,code in [(None,'hold_expiry_required'),(expiry(86410),'hold_expiry_too_long'),(expiry(-1),'hold_expiry_invalid'),('bad','hold_expiry_invalid')]:
            with pytest.raises(ValueError,match=code):
                await call('acquire',dict(resource='daemon',reason='test',expires_at=value))
        with pytest.raises(ValueError,match='hold_unauthorized'):
            await call('acquire',dict(resource='daemon',reason='test',expires_at=expiry()),{})
        held=(await call('acquire',dict(resource='daemon',reason='test',expires_at=expiry(),owner='host:worker')))['hold']
        assert len(held['id'])==37 and held['owner_stream']=='host:worker'
        with pytest.raises(ValueError,match='hold_taken.*'+held['id']+'.*host:worker'):
            await call('acquire',dict(resource='daemon',reason='again',expires_at=expiry()))
        assert (await call('list'))['holds']==[held]
        assert (await call('list',{'resource':'other'}))['holds']==[]
        with pytest.raises(ValueError,match='hold_force_required'):
            await call('release',{'hold_id':held['id']})
        released=(await call('release',{'resource':'daemon','force':True}))['hold']
        assert released['release_cause']=='forced'
        assert (await call('list'))['holds']==[]
        with pytest.raises(ValueError,match='hold_not_live'):
            await call('release',{'hold_id':held['id'],'force':True})
        own=(await call('acquire',dict(resource='daemon',reason='test',expires_at=expiry()),auth(h)))['hold']
        assert (await call('release',{'hold_id':own['id']},auth(h)))['hold']['release_cause']=='released'
    run(tmp_path,body)


def test_expired_rows_and_fresh_store(tmp_path):
    async def body(h):
        holds=Holds(h.store,h.composite)
        await h.store.submit(lambda c:(c.execute("INSERT INTO holds (id,resource,owner_stream,reason,acquired_at,expires_at) VALUES ('old','r','owner','reason','2000-01-01T00:00:00Z','2000-01-02T00:00:00Z')"),c.commit()))
        assert (await holds.request('list',{},OP))['holds']==[]
        with pytest.raises(ValueError,match='hold_not_live'):
            await holds.request('release',{'resource':'r','force':True},OP)
        assert (await holds.request('acquire',{'resource':'r','reason':'new','expires_at':expiry()},OP))['hold']['id']!='old'
        with pytest.raises(ValueError,match='hold_unauthorized'):
            await holds.request('list',{}, {})
    run(tmp_path,body)


def test_ordinary_owner_and_invalid_arguments(tmp_path):
    async def body(h):
        holds=Holds(h.store,h.composite)
        await h.store.submit(initialize)
        seat=await h.store.open_session('host','worker',provider='claude',pane_pid='4243')
        worker={'token_verified':True,'stream_id':'host:worker','session_generation':seat['session_generation']}
        args={'resource':'r','reason':'test','expires_at':expiry(),'owner':'host:worker'}
        with pytest.raises(ValueError,match='hold_unauthorized'):
            await holds.request('acquire',args,worker)
        row=(await holds.request('acquire',args,OP))['hold']
        assert (await holds.request('list',{},worker))['holds']==[row]
        assert (await holds.request('release',{'hold_id':row['id']},worker))['hold']['release_cause']=='released'
        args['owner']='host:someone_else'
        await h.store.open_session('host','someone_else',provider='claude',pane_pid='4244')
        row=(await holds.request('acquire',args,OP))['hold']
        with pytest.raises(ValueError,match='hold_unauthorized'):
            await holds.request('release',{'hold_id':row['id'],'force':True},worker)
        for bad in ({}, {'hold_id':row['id'],'resource':'r'}):
            with pytest.raises(ValueError,match='hold_arguments_invalid'):
                await holds.request('release',bad,OP)
        for overrides in ({'resource':''},{'reason':''},{'owner':' '}):
            with pytest.raises(ValueError,match='hold_arguments_invalid'):
                await holds.request('acquire',{**args,**overrides},OP)
        for bad in ({**worker,'session_generation':'stale'},{**worker,'scoped_principal':'restricted'},{**worker,'dot_principal':'dot'}):
            with pytest.raises(ValueError,match='hold_unauthorized'):
                await holds.request('acquire',args,bad)
    run(tmp_path,body)


@pytest.mark.parametrize('identity', ['token_verified','operator_authenticated','service_authenticated','scoped_principal','dot_principal'])
def test_list_any_authenticated_identity(tmp_path, identity):
    async def body(h):
        holds=Holds(h.store,h.composite)
        await h.store.submit(initialize)
        assert (await holds.request('list',{}, {identity:True}))['holds']==[]
    run(tmp_path,body)


def test_acquire_serializes_and_normalizes_iso_expiry(tmp_path):
    async def body(h):
        holds=Holds(h.store,h.composite)
        await h.store.submit(initialize)
        args={'resource':'shared','reason':'test','expires_at':expiry()}
        results=await asyncio.gather(*(holds.request('acquire',args,OP) for _ in range(2)),return_exceptions=True)
        assert sum(isinstance(r,dict) for r in results)==1
        assert sum(isinstance(r,ValueError) and str(r).startswith('hold_taken') for r in results)==1
        row=(await holds.request('list',{},OP))['holds'][0]
        assert row['expires_at'].endswith('Z')
        assert row['owner_stream']=='operator:test'
        assert (await holds.request('release',{'resource':'shared'},OP))['hold']['release_cause']=='released'
        with pytest.raises(ValueError,match='hold_expiry_invalid'):
            await holds.request('acquire',{**args,'expires_at':'2099-01-01T12:00:00'},OP)
    run(tmp_path,body)


def test_release_a_writer_acquires_against_migrated_table(tmp_path):
    """Release A's named-column writer survives the release B additive column."""
    async def body(h):
        holds=Holds(h.store,h.composite)
        await h.store.submit(initialize)
        def migrate(conn):
            if 'owner_generation' not in {r[1] for r in conn.execute('PRAGMA table_info(holds)')}:
                conn.execute('ALTER TABLE holds ADD COLUMN owner_generation TEXT')
            conn.commit()
        await h.store.submit(migrate)
        row=(await holds.request('acquire',{'resource':'r','reason':'test','expires_at':expiry()},OP))['hold']
        assert row['owner_stream']=='operator:test' and row['owner_generation'] is None
        assert (await holds.request('release',{'hold_id':row['id']},OP))['hold']['release_cause']=='released'
    run(tmp_path,body)


def _rows(h, sql, params=()):
    return h.store.submit(lambda c: [dict(r) for r in c.execute(sql, params)])


async def _gate_rows(h, owner):
    """A gate lease by resource prefix (legacy null generation) and one by gate_requests.hold_id."""
    def op(conn):
        with conn:
            conn.execute("INSERT INTO holds (id,resource,owner_stream,reason,acquired_at,expires_at) VALUES "
                         "('gate-legacy','gate-runner:host',?,'gate','2026-01-01T00:00:00Z',NULL)", (owner,))
            conn.execute("INSERT INTO holds (id,resource,owner_stream,reason,acquired_at,expires_at) VALUES "
                         "('gate-linked','some-runner',?,'gate','2026-01-01T00:00:00Z',NULL)", (owner,))
            conn.execute("INSERT INTO gate_requests (id,resource,owner_stream,spec,commit_sha,launcher_pid,"
                         "process_start,secret_hash,expect_seconds,max_seconds,position,asked_at,last_poll,state,hold_id) "
                         "VALUES ('g1','some-runner',?,'s','c',1,'p','h',1,1,1,0,0,'running','gate-linked')", (owner,))
    await h.store.submit(op)


async def _worker(h, name='worker', pid='4243'):
    seat = await h.store.open_session('host', name, provider='claude', pane_pid=pid)
    return 'host:' + name, seat['session_generation']


def test_acquire_with_owner_resolves_owner_generation_not_caller(tmp_path):
    async def body(h):
        holds = Holds(h.store, h.composite)
        worker, gen = await _worker(h)
        assert gen != h.generation
        row = (await holds.request('acquire', {'resource': 'r', 'reason': 'x', 'expires_at': expiry(),
                                               'owner': worker}, auth(h)))['hold']
        assert row['owner_stream'] == worker and row['owner_generation'] == gen
        own = (await holds.request('acquire', {'resource': 'r2', 'reason': 'x', 'expires_at': expiry()}, auth(h)))['hold']
        assert own['owner_generation'] == h.generation
        assert (await holds.request('acquire', {'resource': 'r3', 'reason': 'x', 'expires_at': expiry()}, OP))['hold']['owner_generation'] is None
    run(tmp_path, body)


def test_acquire_for_closed_owner_refused(tmp_path):
    async def body(h):
        holds = Holds(h.store, h.composite)
        args = {'resource': 'r', 'reason': 'x', 'expires_at': expiry(), 'owner': 'host:never'}
        with pytest.raises(ValueError, match='hold_owner_closed'):
            await holds.request('acquire', args, OP)
        worker, gen = await _worker(h)
        await h.store.mark_closed('host', 'worker', closed_at='2026-12-13T00:00:00Z', pane_status='gone',
                                  expected_generation=gen, close_kind='test')
        with pytest.raises(ValueError, match='hold_owner_closed'):
            await holds.request('acquire', {**args, 'owner': worker}, OP)
        assert await _rows(h, 'SELECT * FROM holds') == []
    run(tmp_path, body)


def test_close_releases_advisory_holds_holder_closed(tmp_path):
    async def body(h):
        holds = Holds(h.store, h.composite)
        worker, gen = await _worker(h)
        other, _ = await _worker(h, 'other', '4244')
        mine = (await holds.request('acquire', {'resource': 'r', 'reason': 'x', 'expires_at': expiry(), 'owner': worker}, OP))['hold']
        theirs = (await holds.request('acquire', {'resource': 'o', 'reason': 'x', 'expires_at': expiry(), 'owner': other}, OP))['hold']
        await h.store.mark_closed('host', 'worker', closed_at='2026-12-13T00:00:00Z', pane_status='gone',
                                  expected_generation=gen, close_kind='test')
        rows = {r['id']: r for r in await _rows(h, 'SELECT * FROM holds')}
        assert rows[mine['id']]['release_cause'] == 'holder_closed' and rows[mine['id']]['released_at']
        assert rows[theirs['id']]['released_at'] is None
        assert (await holds.request('list', {}, OP))['holds'] == [theirs]
    run(tmp_path, body)


def test_gate_owned_holds_untouched_on_close_handoff_transfer(tmp_path):
    async def body(h):
        from coordination_holds import reassign_owner_holds_conn
        worker, gen = await _worker(h)
        successor, sgen = await _worker(h, 'successor', '4244')
        await _gate_rows(h, worker)
        before = await _rows(h, 'SELECT * FROM holds ORDER BY id')
        # Handoff and host transfer share the reassignment step.
        assert await h.store.submit(lambda c: reassign_owner_holds_conn(c, worker, gen, successor, sgen)) == []
        assert await h.store.handoff_custody_move(worker, gen, successor, sgen) == {
            'notices_moved': 0, 'holds_moved': 0, 'notice_ids': [], 'hold_ids': []}
        await h.store.mark_closed('host', 'worker', closed_at='2026-12-13T00:00:00Z', pane_status='gone',
                                  expected_generation=gen, close_kind='test')
        assert await _rows(h, 'SELECT * FROM holds ORDER BY id') == before
    run(tmp_path, body)


def test_transfer_reassigns_advisory_holds(tmp_path, monkeypatch):
    import store_host_transfer
    import thread_registry
    # Route carry needs a full transfer record; this test owns only the hold step.
    monkeypatch.setattr(store_host_transfer, '_carry_routes', lambda *a: None)
    async def body(h):
        await h.store.submit(thread_registry.initialize)
        holds = Holds(h.store, h.composite)
        worker, gen = await _worker(h)
        target, tgen = await _worker(h, 'target', '4244')
        row = (await holds.request('acquire', {'resource': 'r', 'reason': 'x', 'expires_at': expiry(), 'owner': worker}, OP))['hold']
        def move(conn):
            with conn:
                store_host_transfer._move_custody(conn, 'transfer-test', worker, gen, target, tgen)
        await h.store.submit(move)
        moved = (await _rows(h, 'SELECT * FROM holds WHERE id=?', (row['id'],)))[0]
        assert (moved['owner_stream'], moved['owner_generation'], moved['released_at']) == (target, tgen, None)
        mover = {'token_verified': True, 'stream_id': target, 'session_generation': tgen}
        assert (await holds.request('release', {'hold_id': row['id']}, mover))['hold']['release_cause'] == 'released'
    run(tmp_path, body)


def test_restart_keeps_reassigned_holds(tmp_path):
    async def body(h):
        holds = Holds(h.store, h.composite)
        worker, gen = await _worker(h)
        target, tgen = await _worker(h, 'target', '4244')
        row = (await holds.request('acquire', {'resource': 'r', 'reason': 'x', 'expires_at': expiry(), 'owner': worker}, OP))['hold']
        assert (await h.store.handoff_custody_move(worker, gen, target, tgen))['hold_ids'] == [row['id']]
    run(tmp_path, body)
    from store import Store
    store = Store(str(tmp_path / 'store.db')); store.start()
    try:
        rows = asyncio.run(_reread(store))
    finally:
        store.stop()
    assert [(r['owner_stream'], r['released_at']) for r in rows] == [('host:target', None)]


async def _reread(store):
    return await store.submit(lambda c: [dict(r) for r in c.execute('SELECT * FROM holds')])
