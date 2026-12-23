'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createAssistantThreadLabels, replyRoute } = require('../renderer/next/assistant_thread_labels');
const { readThreadList } = require('../renderer/next/threads_read_model');
const { threadMarks } = require('../pentacle-chat-core/src/services/threadMarks.ts');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const a = 'thr-' + 'a'.repeat(32), b = 'thr-' + 'b'.repeat(32), c = 'thr-' + 'c'.repeat(32);
const scope = { namespace: 'a'.repeat(64), connectionGeneration: '1' };
const row = id => ({ ...wire.list.threads[0], thread_id: id, canonical_thread_id: id, title: 'Name ' + id, filing: {...wire.list.threads[0].filing, mark:id} });
const show = id => ({ ...wire.show, ...row(id), type: 'thread_ledger.thread.show.ok' });
const rows = readThreadList({ ...wire.list, threads: [row(a), row(b)] });
const input = { threadOrigin: {direction:'for', threadIds:[b,a]} };
const answer = { threadOrigin: {direction:'from', threadId:c} };

test('Assistant label projection uses the whole browse population, exact off-list show and independently proven write target', async () => {
  const shows = [], reads = [], changes = [];
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet:async () => scope, threadShow:async (_,id) => { shows.push(id); return show(id); }},
    readBrowse:async options => { reads.push(options.refresh); return rows; },
    primary:()=> 'assistant:assistant', items:()=>[input,answer], getInventory:()=>({}), onChange:()=>changes.push(true),
  });
  await projection.request();
  assert.deepEqual(shows,[c]);
  assert.deepEqual(reads,[false]);
  assert.equal(projection.labels().get(a).mark, threadMarks([a,b]).get(a));
  assert.equal(projection.labels().get(b).mark, threadMarks([a,b]).get(b));
  assert.equal(projection.labels().get(c).mark, threadMarks([c]).get(c));
  assert.equal(projection.labels().get(c).writable,true);
  assert.equal(projection.labels().get(a).writable,false);
  assert.equal(changes.length,1);
});

test('a scope change and an exact show refusal erase labels, with no substitute destination', async () => {
  let current = scope, resolve, delayed = false;
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet: async()=>current, threadShow:async (_,id)=>delayed ? new Promise(done=>{resolve=done;}) : show(id) },
    readBrowse:async()=>rows, primary:()=> 'assistant:assistant', items:()=>[input,answer], getInventory:()=>({}), onChange(){},
  });
  await projection.request();
  assert.equal(projection.labels().size,3);
  delayed = true;
  const pending = projection.request(true);
  while(!resolve) await new Promise(done=>setImmediate(done));
  current = {...scope,connectionGeneration:'2'};
  projection.clear();
  resolve(show(c));
  await pending;
  assert.equal(projection.labels().size,0);
  delayed = false;
  await projection.request();
  assert.equal(projection.labels().size,3);
  assert.equal(replyRoute({...show(c), canonical_thread_id:a},c),null);
  assert.equal(replyRoute({...show(c), chat:{stream_id:'x',generation:'g'}},c),null);
});

test('redacted supplemental browse and exact show cannot label an old origin', async () => {
  const hidden = id => ({thread_id:id, canonical_thread_id:id, merged_into:null, state:'open', title:'Private thread'});
  const deniedRows = readThreadList({...wire.list, threads:[hidden(a),row(b)]});
  const projection = createAssistantThreadLabels({
    cc:{threadScopeGet:async()=>scope,threadShow:async(_,id)=>({...hidden(id),type:'thread_ledger.thread.show.ok'})},
    readBrowse:async()=>deniedRows,primary:()=> 'assistant:assistant',items:()=>[input,answer],getInventory:()=>({}),onChange(){},
  });
  await projection.request();
  assert.deepEqual([...projection.labels().keys()],[b]);
});

test('a session list reads labels again only when a chat came, went, restarted or was renamed', async () => {
  let reads = 0, scopes = 0, seats = 'x 1 Name';
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet:async()=>{ scopes++; return scope; }, threadShow:async (_,id)=>show(id) }, readBrowse:async()=>{ reads++; return rows; },
    primary:()=> 'assistant:assistant', items:()=>[input,answer], getInventory:()=>({}), onChange(){}, seats:()=>seats,
  });
  await projection.sessionsChanged();
  assert.deepEqual([reads,scopes],[0,0]);
  await projection.request();
  scopes = 0;
  for (let list = 0; list < 20; list++) await projection.sessionsChanged();
  assert.deepEqual([reads,scopes],[1,20],'an unchanged list costs one small scope check');
  scopes = 0;
  await Promise.all(Array.from({length:20},()=>projection.sessionsChanged()));
  assert.equal(scopes,1,'a slow check is not repeated while it runs');
  assert.equal(projection.labels().size,3);
  for (const next of ['x 2 Name','x 2 New name']) {
    seats = next;
    void projection.sessionsChanged();
    assert.equal(projection.labels().size,0,'an old reply destination or title goes at once');
    await projection.request();
    assert.equal(projection.labels().size,3);
  }
  const settled = reads;
  await projection.sessionsChanged();
  assert.equal(reads,settled);
});

test('labels and quote go when the page loses its access although no chat changed', async () => {
  for (const lost of [async()=>null, async()=>({...scope,namespace:'b'.repeat(64)}), async()=>{ throw new Error('gone'); }]) {
    let readScope = async()=>scope, quotes = 0, reads = 0;
    const projection = createAssistantThreadLabels({
      cc:{ threadScopeGet:()=>readScope(), threadShow:async (_,id)=>show(id) },
      readBrowse:async()=>{ reads++; return readScope === lost ? null : rows; },
      primary:()=> 'assistant:assistant', items:()=>[input,answer], getInventory:()=>({}), onChange(){}, seats:()=>'x 1',
      onScopeLost:()=>{ quotes++; },
    });
    await projection.request();
    await projection.sessionsChanged();
    assert.deepEqual([projection.labels().size,quotes],[3,0]);
    readScope = lost;
    await projection.sessionsChanged();
    assert.deepEqual([projection.labels().size,quotes],[0,1]);
    await projection.request();
    assert.equal(projection.labels().size,0);
  }
});
