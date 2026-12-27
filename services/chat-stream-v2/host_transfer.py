"""One fixed FD/advisor/helper migration, owned and recovered by the daemon."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import json
import time

import store_host_transfer as journal
from sessions import VerbError


class ActorFence:
    """One seat's commands. Used whole, it admits one command at a time.

    A tell or send that waits at another pane holds only `commands`, and a
    reply to the operator holds only `replies`, so that reply is not kept
    waiting by them. Every other holder, transfer and handoff included, takes
    both in this order and so still excludes both.
    """

    def __init__(self):
        self.commands, self.replies = asyncio.Lock(), asyncio.Lock()

    def locked(self):
        return self.commands.locked() or self.replies.locked()

    async def acquire(self):
        await self.commands.acquire()
        try:
            await self.replies.acquire()
        except BaseException:
            self.commands.release()
            raise
        return True

    def release(self):
        self.replies.release()
        self.commands.release()

    async def __aenter__(self):
        await self.acquire()

    async def __aexit__(self, *_exc):
        self.release()


class HostTransfer:
    def __init__(self, server):
        self.server=server
        self.store=server.store
        self.tasks={}
        self.actor_locks={}
        self.retries={}
        self.task_attempts={}
        self.stopping=False

    def actor_lock(self, actor):
        return self.actor_locks.setdefault(tuple(actor), ActorFence())

    async def read(self,cid):
        return await self.store.submit(lambda c: journal.load(c,cid))

    async def mutate(self,fn,*,credential=False):
        registry=self.server.operator_credential_registry if credential else None
        return await self.store.submit(lambda c: journal.transaction(c,fn,registry))

    async def start(self):
        rows=await self.store.submit(lambda c: [r[0] for r in c.execute(
            "SELECT command_id FROM v2_host_transfers WHERE state IN ('preparing','committed') "
            "OR (state IN ('cancelled','failed','expired') AND COALESCE(json_extract(data,'$.cleanup_complete'),0)=0)")])
        for cid in rows: self.schedule(cid)

    async def stop(self):
        self.stopping=True
        for timer in self.retries.values(): timer.cancel()
        for task in self.tasks.values(): task.cancel()
        await asyncio.gather(*self.tasks.values(),return_exceptions=True)

    def retry(self,cid):
        if self.stopping: return
        previous=self.retries.pop(cid,None)
        if previous is not None: previous.cancel()
        self.retries[cid]=asyncio.get_running_loop().call_later(2,self.schedule,cid)

    def schedule(self,cid,attempt_id=None):
        if self.stopping: return
        if cid in self.tasks and not self.tasks[cid].done():
            if attempt_id is not None and attempt_id!=self.task_attempts.get(cid):
                self.tasks[cid].add_done_callback(lambda _: self.schedule(cid,attempt_id))
            return
        self.task_attempts[cid]=attempt_id
        # A source RPC context must never leak into daemon recovery work.
        token=journal.actor_context.set(None)
        try: self.tasks[cid]=asyncio.create_task(self.drive(cid))
        finally: journal.actor_context.reset(token)

    async def operation(self,msg):
        auth=msg.get('_auth_context') or {}
        cid=msg.get('command_id')
        action=msg.get('action','status')
        mode=msg.get('mode')
        new_actions={'authorize','authorization-status','authorization-revoke','resume'}
        if mode not in {None,journal.STANDING_MODE}:
            raise journal.TransferError('transfer_action_invalid')
        common={'type','action','mode','request_id','composite_stream_id','from_stream_id','stream_token','local_admin_token','protocol'}
        fields={
            'authorize':{'authorization_id','command_id','dispatch_id','destination','members','expires_at','extension_evidence'},
            'authorization-status':{'authorization_id'},
            'authorization-revoke':{'authorization_id','expected_revision','reason'},
            'resume':{'authorization_id','expected_revision','command_id','expected_attempt'},
            'request':{'command_id','dispatch_id','destination','members','pointers'},
            'ready':{'command_id','pointer_digest','attempt_id'},
            'status':{'command_id'},'cancel':{'command_id','expected_attempt'},
        }
        if action not in fields or action in new_actions and mode!=journal.STANDING_MODE:
            raise journal.TransferError('transfer_action_invalid')
        if action=='request' and mode==journal.STANDING_MODE:
            fields[action]|={'authorization_id','expected_revision'}
        if any(not k.startswith('_') and k not in common|fields[action] for k in msg):
            raise journal.TransferError('transfer_action_invalid')
        retired=auth.get('retired_transfer_owner')
        if retired:
            if action=='authorization-status':
                a=await self.store.submit(lambda c:journal.authorization(c,msg.get('authorization_id')))
                journal.require_composite(a,msg)
                if (a['actor'],a['actor_generation'])!=(retired['stream_id'],retired['session_generation']):
                    raise journal.TransferError('transfer_status_unauthorized')
                return {'type':'assistant.transfer.ok','authorization':journal.public_authorization(a)}
            row=await self.read(cid)
            if not row or (row['actor'],row['actor_generation']) != (retired['stream_id'],retired['session_generation']):
                raise journal.TransferError('transfer_status_unauthorized')
            if row.get('authorization_id'): journal.require_composite(row,msg)
            if action=='request':
                if row.get('authorization_id'):
                    replay=await self.store.submit(lambda c: c.execute('SELECT response FROM v2_host_transfer_requests WHERE request_id=?',(msg.get('request_id'),)).fetchone())
                    if not replay or msg.get('authorization_id')!=row['authorization_id']:
                        raise journal.TransferError('transfer_command_conflict')
                    # Recheck the exact payload, with the original authenticated identity.
                    await self.store.submit(lambda c: journal.request_identity(c,msg,{'token_verified':True,**retired}))
                else:
                    payload={k:msg.get(k) for k in ('dispatch_id','destination')}
                    payload.update(members=sorted(msg.get('members') or []),pointers=msg.get('pointers',{}),intent='full-authority-transfer/v1')
                    if journal.digest(payload)!=row['digest']: raise journal.TransferError('transfer_command_conflict')
            elif action!='status': raise journal.TransferError('transfer_status_unauthorized')
            return {'type':'assistant.transfer.ok','command':journal.public_command(row),'seats':await self.store.submit(lambda c:journal.seats(c,cid))}
        composite=self.server._composite_for_message(msg)
        if composite is None or not composite.enabled or not composite.config.direct_primary:
            raise journal.TransferError('transfer_composite_unavailable')
        if action in {'status','ready','cancel'}:
            existing=await self.read(cid)
            if existing and existing.get('authorization_id'): journal.require_composite(existing,msg)
            if existing and not existing.get('authorization_id') and (mode is not None or msg.get('attempt_id') is not None or msg.get('expected_attempt') is not None):
                raise journal.TransferError('transfer_action_invalid')
        if action in {'authorization-status','authorization-revoke'}:
            if action=='authorization-status':
                def read_authorization(c):
                    a=journal.authorization(c,msg.get('authorization_id'))
                    journal.require_composite(a,msg)
                    if a['composite']!=composite.config.stream_id: raise journal.TransferError('transfer_authorization_conflict')
                    journal.authorization_reader(c,a,auth)
                    return journal.public_authorization(a)
                a=await self.store.submit(read_authorization)
            else:
                async with self.server.sessions.assistant.authority_lock:
                    a=await self.mutate(lambda c:journal.revoke_authorization(c,msg,auth),credential=True)
                if a.get('_error'): raise journal.TransferError(a['_error'])
                self.schedule(a['command_id']) if await self.read(a['command_id']) else None
            return {'type':'assistant.transfer.ok','authorization':a}
        if action in {'authorize','request','resume'}:
            hosts=self.server.hosts
            if hosts is None: raise journal.TransferError('transfer_hosts_unavailable')
            trusted={hosts.local_host,*hosts.peers}
            advisor=await self.store.get('assistant.authority.stream_id')
            if advisor is None: advisor=composite.env_config.authority_stream_id
            helpers={k:getattr(composite.config,k) for k in ('luna_stream_id',) if getattr(composite.config,k)}
            context=dict(name=composite.env_config.name,composite=composite.config.stream_id,
                env_binding=composite._env_binding(),advisor=advisor,helpers=helpers,
                trusted_hosts=trusted,registry=self.server.operator_credential_registry)
            if action=='authorize':
                a=await self.mutate(lambda c:journal.authorize(c,msg,auth,**context),credential=True)
                return {'type':'assistant.transfer.ok','authorization':a}
            if mode==journal.STANDING_MODE:
                a=await self.store.submit(lambda c:journal.authorization(c,msg.get('authorization_id')))
                journal.require_owner(a,auth)
                journal.require_composite(a,msg)
                if cid!=a['command_id']: raise journal.TransferError('transfer_authorization_conflict')
                # Authenticate replay before expensive checks; replay never spawns.
                replay=await self.store.submit(lambda c:journal.request_identity(c,msg,auth)[2])
                if replay is not None:
                    return {'type':'assistant.transfer.ok','command':replay,'seats':await self.store.submit(lambda c:journal.seats(c,cid))}
                if action=='resume':
                    prior=await self.read(cid)
                    if not prior: raise journal.TransferError('transfer_unknown')
                    await self.verify_pointers(prior)
                    if prior.get('last_error')=='transfer_effect_busy':
                        if any(lock.locked() for lock in self.actor_locks.values()) or self.server.lane_rulings and any(lock.locked() for lock in self.server.lane_rulings._release_locks.values()):
                            raise journal.TransferError('transfer_effect_busy')
                    fn=journal.resume_authorized
                else:
                    candidate={**a['scope_row'],'pointers':msg.get('pointers')}
                    journal.validate_pointers(candidate,candidate['pointers'],trusted)
                    await self.verify_pointers(candidate)
                    fn=journal.start_authorized
                async with self.server.sessions.assistant.authority_lock:
                    def start_attempt(c):
                        self.check_runtime_scope(c,a['scope_row'])
                        return fn(c,msg,auth,self.server.operator_credential_registry,trusted)
                    row=await self.mutate(start_attempt,credential=True)
            else:
                row=await self.mutate(lambda c:journal.claim(c,msg,auth,**context),credential=True)
            self.schedule(cid,row.get('attempt_id'))
        elif action=='ready':
            await self.mutate(lambda c:journal.ready(c,cid,auth,msg.get('pointer_digest'),msg.get('attempt_id')))
            row=await self.read(cid)
            self.schedule(cid)
        elif action=='cancel':
            async with self.server.sessions.assistant.authority_lock:
                row=await self.mutate(lambda c:journal.cancel(c,cid,auth,msg),credential=True)
            self.schedule(cid)
        else:
            row=await self.read(cid)
            if not row: raise journal.TransferError('transfer_unknown')
            parts=await self.store.submit(lambda c:journal.seats(c,cid))
            pairs={(row['actor'],row['actor_generation']),*((p['target'],p['target_generation']) for p in parts)}
            if not (auth.get('token_verified') and (auth.get('stream_id'),auth.get('session_generation')) in pairs or journal.independent_admin(auth)):
                raise journal.TransferError('transfer_status_unauthorized')
        result={'type':'assistant.transfer.ok','command':journal.public_command(row),
                'seats':await self.store.submit(lambda c:journal.seats(c,cid))}
        if row.get('authorization_id'):
            result['authorization']=await self.store.submit(lambda c:journal.public_authorization(journal.authorization(c,row['authorization_id'])))
            result['attempts']=await self.store.submit(lambda c:journal.attempts(c,cid))
        return result

    def check_runtime_scope(self,conn,row):
        composite=self.server._composite_for(row['composite'])
        if composite is None or not composite.enabled or not composite.config.direct_primary:
            raise journal.TransferError('transfer_composite_unavailable')
        hosts=self.server.hosts
        if hosts is None or row['destination'] not in {hosts.local_host,*hosts.peers}:
            raise journal.TransferError('transfer_host_untrusted')
        binding=journal._binding_conn(conn,composite._env_binding(),name=composite.env_config.name)
        if composite.env_config.name!=row['name'] or any(binding[k]!=row['binding'][k] for k in ('stream_id','generation','revision')):
            raise journal.TransferError('transfer_authority_changed')
        overrides=conn.execute('SELECT v FROM kv WHERE k=?',('assistant.transfer.helpers.'+row['name'],)).fetchone()
        overrides=json.loads(overrides[0]) if overrides else {}
        helpers={k:overrides.get(k,getattr(composite.config,k)) for k in ('luna_stream_id',)}
        helpers={k:v for k,v in helpers.items() if v}
        advisor=conn.execute("SELECT v FROM kv WHERE k='assistant.authority.stream_id'").fetchone()
        advisor=advisor[0] if advisor else composite.env_config.authority_stream_id
        if helpers!=row['helpers'] or advisor!=row['advisor']:
            raise journal.TransferError('transfer_helper_changed')

    async def verify_pointers(self,row):
        hosts=self.server.hosts
        await hosts.ensure_reachable(row['destination'],'transfer')
        # Hash on the recorded host, never treat another host's path as local.
        for refs in row['pointers'].values():
            for ref in refs:
                await hosts.ensure_reachable(ref['host'],'transfer pointer')
                code,out=await hosts.run_command(ref['host'],'python3','-c',
                    'import hashlib,sys;print(hashlib.file_digest(open(sys.argv[1],"rb"),"sha256").hexdigest())',ref['path'])
                if code or out.strip()!=ref['sha256']:
                    raise journal.TransferError('transfer_pointer_unavailable')

    async def prepare(self,row):
        rulings = getattr(self.server, 'lane_rulings', None)
        if rulings is not None:
            manager = rulings.advisor_sessions
            async with manager.lock:
                records = await self.store.submit(lambda c: [dict(r) for r in c.execute(
                    "SELECT * FROM v2_advisor_sessions WHERE ended_at IS NULL")])
                for record in records:
                    if not await manager.finish(record, 'host_transfer'):
                        raise journal.TransferError('advisor_session_cleanup_pending')
        if self.server.spawnctl is None: raise journal.TransferError('transfer_spawn_unavailable')
        await self.mutate(lambda c:(self.check_runtime_scope(c,row),journal.check_source(c,row,self.server.operator_credential_registry)),credential=True)
        await self.verify_pointers(row)
        parts=await self.store.submit(lambda c: journal.seats(c,row['command_id']))
        for part in parts:
            if part['target_generation']: continue
            source=row['sources'][part['source']]
            host,name=part['target'].split(':',1)
            # No parent or handoff lineage until authority commit. A persistent
            # reservation fence already denies this name all ordinary seat RPCs.
            message={'type':'spawn','host':host,'session_name':name,
                'request_id':'transfer:'+row['command_id']+':'+name,
                'idempotency_key':'transfer:'+row['command_id']+':'+name,
                'provider':source['provider'],'model':source['effective_model'],
                'effort':source['effective_effort'],'role':'worker','visibility':'hidden',
                'objective':'Prepare the commissioned host transfer; await daemon authority commitment.',
                'no_watch':True,'self_close_on_completion':False,
                'initial_prompt':json.dumps({'migration':row['command_id'],'source':part['source'],
                    'pointers':row['pointers'].get(part['source'],[]),
                    'instructions':'Read and verify the recorded host/path/hash pointers. Use agent-orch assistant transfer ready with this command id and pointer digest. Until status says committed, only readiness and status are authorized.',
                    'attempt_id':row.get('attempt_id'),
                    'pointer_digest':journal.digest(row['pointers'].get(part['source'],[]))}),
                '_auth_context':{'service_authenticated':True,'service_actor':'daemon:host-transfer'}}
            account=source.get('account_binding')
            account=json.loads(account) if isinstance(account,str) else account
            if account:
                message['account']=account['alias']
            existing=await self.store.fetch_session(host,name)
            if existing is None:
                result=await self.server.spawnctl.spawn(message,self.server.local_host,
                    continuation=(source["provider"], source["effective_model"], source["effective_effort"]))
                if result.get('type')!='spawn.ok': raise journal.TransferError('transfer_preparation_failed')
            # Spawn may acknowledge admission before the provider is ready. Its
            # existing reservation/outcome remains the only spawn obligation.
            while True:
                fresh=await self.read(row['command_id'])
                if fresh['state']!='preparing' or fresh.get('attempt_id')!=row.get('attempt_id'): return
                journal._fresh(fresh,time.time())
                existing=await self.store.fetch_session(host,name)
                if existing and existing.get('bootstrap_state')=='ready':
                    if account:
                        actual=existing.get('account_binding') or {}
                        if (actual.get('alias')!=account['alias'] or actual.get('host')!=host
                                or actual.get('provider')!=source['provider'] or not actual.get('generation')):
                            raise journal.TransferError('transfer_account_binding_mismatch')
                    break
                if existing and existing.get('status')!='open': raise journal.TransferError('transfer_preparation_failed')
                outcome=await self.store.get_spawn_outcome(host,name)
                if outcome and outcome.get('state') in {'failed','cancelled'}:
                    raise journal.TransferError('transfer_preparation_failed')
                await asyncio.sleep(.1)
            await self.mutate(lambda c: journal.prepared(c,row['command_id'],part['target'],existing['session_generation'],row.get('attempt_id')))

    async def commit(self,row):
        sessions=self.server.sessions
        composite=self.server._composite_for(row['composite'])
        if composite is None: raise journal.TransferError('transfer_composite_unavailable')
        # Drain producers before locks their effect paths acquire. Never wait
        # for a ruling release while holding authority/lifecycle/graph locks.
        async with AsyncExitStack() as stack:
            for index,sid in enumerate([row['actor'], *sorted(set(row['sources'])-{row['actor']})]):
                lock=self.actor_lock((sid,row['sources'][sid]['session_generation']))
                # A ruling can own one actor while a detached release needs
                # another. Never wait on a second actor with the first held.
                # Refusal releases this partial drain and retains the source.
                if index and lock.locked():
                    raise journal.TransferError('transfer_effect_busy')
                await stack.enter_async_context(lock)
            rulings=self.server.lane_rulings
            if rulings is not None:
                for key in sorted(rulings._release_locks):
                    lock=rulings._release_locks[key]
                    if lock.locked():
                        raise journal.TransferError('transfer_effect_busy')
                    await stack.enter_async_context(lock)
            parts=await self.store.submit(lambda c: journal.seats(c,row['command_id']))
            questions = {}
            notify = self.server.notify
            if notify is not None:
                await stack.enter_async_context(notify._host_transfer_lock)
                # Include questions whose guard may be bound after this read. The
                # writer matches the actual bindings before releasing the lock.
                questions = await notify._db.call('host_transfer_questions', parts)
            await stack.enter_async_context(composite._binding_lock)
            if self.store.front_desk_effect_gate.locked():
                raise journal.TransferError('transfer_effect_busy')
            await stack.enter_async_context(self.store.front_desk_fence())
            await stack.enter_async_context(sessions.assistant.lock)
            await stack.enter_async_context(sessions.assistant.authority_lock)
            for sid in sorted({*row['sources'],*(p['target'] for p in parts)}):
                await stack.enter_async_context(sessions._lifecycle_lock(*sid.split(':',1)))
            await stack.enter_async_context(sessions._graph_lock)
            async def committed_and_published():
                def commit_current(c):
                    self.check_runtime_scope(c,row)
                    return journal.commit(c,row['command_id'],self.server.operator_credential_registry,
                                          attempt_id=row.get('attempt_id'), questions=questions)
                result=await self.mutate(commit_current,credential=True)
                await composite.load_binding()
                await sessions.refresh()
                # Queued input paused on the old binding resolves against the new one now.
                composite.wake_route_worker()
                return result
            # Cancellation cannot leave a committed grant paired with a stale
            # routing cache in this running daemon. Restart reads durable state.
            task=asyncio.create_task(committed_and_published())
            try: return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def drive(self,cid):
        expected_attempt=None
        try:
            row=await self.read(cid)
            expected_attempt=row.get('attempt_id')
            if row['state']=='preparing':
                await self.prepare(row)
                while True:
                    row=await self.read(cid)
                    if row['state']!='preparing' or row.get('attempt_id')!=expected_attempt: break
                    await self.mutate(lambda c:(self.check_runtime_scope(c,row),journal.check_source(c,row,self.server.operator_credential_registry)),credential=True)
                    parts=await self.store.submit(lambda c: journal.seats(c,cid))
                    if all(p['ready'] for p in parts):
                        row=await self.commit(row)
                        break
                    await asyncio.sleep(.1)
            if row['state'] in journal.COMMITTED:
                await self.project_and_cleanup(row)
            elif row['state'] in journal.TERMINAL:
                await self.cleanup_preparations(row)
        except asyncio.CancelledError: raise
        except Exception as exc:
            code=getattr(exc,'code',type(exc).__name__)
            if code=='transfer_clock_regressed':
                def suspend(c):
                    current=journal.load(c,cid)
                    if current.get('attempt_id')!=expected_attempt or current['state']!='preparing': return False
                    current['last_error']=code
                    journal.save(c,current)
                    journal.audit(c,cid,'clock_suspended',detail=code)
                    return True
                if await self.mutate(suspend): self.retry(cid)
                return
            def failed(c):
                row=journal.load(c,cid)
                if row.get('attempt_id')!=expected_attempt: return None
                journal.fail_attempt(c,row,code)
                journal.audit(c,cid,'reconcile_failed',detail=row['last_error'])
                return row
            row=await self.mutate(failed)
            if row is None: return
            if row['state'] not in journal.COMMITTED:
                await self.cleanup_preparations(row)
            else:
                self.retry(cid)

    async def cleanup_preparations(self,row):
        parts=await self.store.submit(lambda c: journal.seats(c,row['command_id']))
        if any(p.get('attempt_id')!=row.get('attempt_id') for p in parts): return
        outcomes={}
        for part in parts:
            host,name=part['target'].split(':',1)
            key='transfer:'+row['command_id']+':'+name
            try:
                if self.server.spawnctl is not None:
                    await self.server.spawnctl.spawn_cancel({'host':host,'target':key},self.server.local_host)
                pending=any(r['host']==host and r['session_name']==name
                            for r in await self.store.reservations(include_expired=True))
                if pending:
                    outcomes[part['target']]='spawn_cleanup_pending'
                    continue
                current=await self.store.fetch_session(host,name)
                if not current or current['status']!='open':
                    outcomes[part['target']]='closed_or_not_created'
                    continue
                generation=part['target_generation']
                if generation is None:
                    spawn=await self.store.get_spawn_outcome(host,name)
                    if not spawn or spawn.get('request_id')!=key:
                        outcomes[part['target']]='preparation_identity_unproved'
                        continue
                    generation=current['session_generation']
                result=await self.server.sessions.close(host,name,reason='cancelled host transfer preparation',
                    expected_generation=generation,operator_confirm=True)
                outcomes[part['target']]='closed' if not any(result.get(k) for k in ('failed','deferred','stale_generation')) else 'close_pending'
            except Exception as exc:
                outcomes[part['target']]=getattr(exc,'code',type(exc).__name__)
        complete=all(v in {'closed','closed_or_not_created'} for v in outcomes.values())
        def record(c):
            current=journal.load(c,row['command_id'])
            if current.get('attempt_id')!=row.get('attempt_id'): return
            current.update(cleanup=outcomes,cleanup_complete=complete);journal.save(c,current)
            if complete: journal.finalize_attempt(c,current)
        await self.mutate(record)
        if not complete: self.retry(row['command_id'])

    async def redeliver_carried(self,row,parts):
        """Deliver every route carried by this commit to its successor, at least once.

        Runs on every drive of a committed command (including after restart), so a
        route may be delivered again; its envelope carries the predecessor warning.
        Receipts are applied through the ordinary fenced path; nothing here retries
        beyond that and nothing is silently dropped.
        """
        composite=self.server._composite_for(row['composite'])
        if composite is None: return
        for part in parts:
            pending=await self.store.submit(lambda c,p=part: journal.carried_routes_pending(c,row['command_id'],p['target'],p['target_generation']))
            for route in pending:
                await composite.redeliver_carried(route)

    async def project_and_cleanup(self,row):
        # Implemented with exact-generation committed succession; no adoption
        # prompt and no inferred authority from an old process's liveness.
        parts=await self.store.submit(lambda c: journal.seats(c,row['command_id']))
        if self.server.notify is not None:
            await self.server.notify.project_host_transfer(parts)
        for part in parts:
            result=await self.server.sessions.close(*part['source'].split(':',1),
                reason='committed host transfer',expected_generation=part['source_generation'],operator_confirm=True)
            if result.get('failed') or result.get('deferred') or result.get('stale_generation'):
                raise journal.TransferError('transfer_cleanup_incomplete')
        await self.redeliver_carried(row,parts)
        def complete(c):
            current=journal.load(c,row['command_id']);current['state']='complete';current['cleanup_complete']=True;journal.save(c,current)
            journal.audit(c,row['command_id'],'complete')
        await self.mutate(complete)
