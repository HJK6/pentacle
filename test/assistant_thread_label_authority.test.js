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

test('a session list reads labels again only when a chat came, went or restarted', async () => {
  let reads = 0, seats = 'x 1';
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet:async()=>scope, threadShow:async (_,id)=>show(id) }, readBrowse:async()=>{ reads++; return rows; },
    primary:()=> 'assistant:assistant', items:()=>[input,answer], getInventory:()=>({}), onChange(){}, seats:()=>seats,
  });
  projection.sessionsChanged();
  assert.equal(reads,0);
  await projection.request();
  for (let list = 0; list < 20; list++) projection.sessionsChanged();
  assert.equal(reads,1);
  assert.equal(projection.labels().size,3);
  seats = 'x 2';
  projection.sessionsChanged();
  assert.equal(projection.labels().size,0,'an old reply destination goes at once');
  await projection.request();
  assert.equal(projection.labels().size,3);
  const settled = reads;
  projection.sessionsChanged();
  assert.equal(reads,settled);
});
