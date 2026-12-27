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
    assert.equal(projection.labels().size,3,'seat churn keeps authorized input and publication labels');
    assert.equal(projection.labels().get(c).writable,false,'the old Reply route goes at once');
    assert.equal(projection.labels().get(c).route,null);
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

test('ordinary browse refresh never publishes a blank Home label and denial clears immediately', async () => {
  const reads = [], frames = [];
  let slow = false;
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet:async()=>scope, threadShow:async(_,id)=>show(id) },
    readBrowse:()=>slow ? new Promise(resolve=>reads.push(resolve)) : rows,
    primary:()=> 'fixture:assistant', items:()=>[answer], getInventory:()=>({}),
    onChange:()=>frames.push(projection.labels().get(c)?.title),
  });
  await projection.request();
  const expected = show(c).title;
  assert.equal(projection.labels().get(c)?.title, expected);
  slow = true;
  for (let i=0; i<3; i++) {
    projection.browseChanged({kind:'list',ticket:i+1});
    assert.equal(projection.labels().get(c)?.title, expected, 'the existing title stays during an ordinary refresh');
    await new Promise(resolve=>setImmediate(resolve));
    slow = false;
    for (const release of reads.splice(0)) release(rows);
    await projection.request();
    slow = true;
  }
  assert.ok(frames.every(title=>title===expected));
  projection.browseChanged({kind:'deny',threadId:c,ticket:4});
  assert.equal(projection.labels().has(c),false);
  projection.clear();
});

test('history names survive a seat refresh without carrying reply authority or surviving a scoped denial', async () => {
  const post = { daemonSeq: 11, threadOrigin: { ...answer.threadOrigin, title: 'Current name' } };
  let seats = 'first', shows = 0, reads = 0;
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet:async()=>scope, threadShow:async(_,id)=>{ shows++; return show(id); } },
    readBrowse:async()=>{ reads++; return rows; }, primary:()=> 'fixture:assistant', items:()=>[post],
    getInventory:()=>({}), seats:()=>seats, onChange(){},
  });
  projection.acceptHistory('fixture:assistant', [{daemon_seq:11}]);
  assert.equal(projection.labels().get(c).title, 'Current name');
  assert.equal(projection.labels().get(c).writable, false);
  await projection.request();
  assert.equal(projection.labels().get(c).title, 'Current name', 'older supplemental detail cannot rename a post');
  for (let i=0; i<10; i++) projection.inventoryChanged();
  assert.deepEqual([reads,shows],[1,1]);
  seats = 'second';
  void projection.sessionsChanged();
  assert.equal(projection.labels().get(c).title, 'Current name');
  assert.equal(projection.labels().get(c).writable, false);
  projection.browseChanged({kind:'source',threadId:c});
  assert.equal(projection.labels().size,0);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(projection.labels().size,0);
  projection.acceptHistory('fixture:assistant', [{daemon_seq:12}]);
  projection.acceptHistory('fixture:assistant', []);
  assert.equal(projection.labels().size,0, 'unrelated history cannot restore withdrawn names');
});

test('Home label lookups share two slots and skip queued rows that left the viewport', async () => {
  const posts = [a,b,c,a].map((threadId, i) => ({ daemonSeq:i+1, threadOrigin:{direction:'from',threadId,title:'Bundled'} }));
  let visible = posts, active = 0, peak = 0;
  const calls = [], gate = Promise.withResolvers();
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet:async()=>scope, async threadShow(_,id) {
      calls.push(id); peak = Math.max(peak, ++active);
      await gate.promise; active--; return show(id);
    } },
    primary:()=> 'fixture:assistant', items:()=>posts, visibleItems:()=>visible,
    readBrowse:async()=>rows, getInventory:()=>({}), onChange(){},
  });
  projection.acceptHistory('fixture:assistant', posts.map(item=>({daemon_seq:item.daemonSeq})));
  const pending = projection.request();
  await new Promise(resolve=>setImmediate(resolve));
  visible = posts.slice(0,2);
  gate.resolve();
  await pending;
  assert.equal(peak,2,'at most two exact reads at a time');
  assert.deepEqual(calls,[a,b],'a duplicate and a scrolled-away post need no read');
  assert.equal(projection.labels().get(c)?.title,'Bundled');
  assert.equal(projection.labels().get(c)?.writable,false);
  visible = [];
  await projection.request(true);
  assert.deepEqual(calls,[a,b],'a hidden transcript starts no exact reads');
  projection.browseChanged({kind:'deny',threadId:c});
  assert.equal(projection.labels().has(c),false,'denial also clears a hidden post');
});

test('Home label denial clears immediately and cancels queued reads before delayed shows finish', async () => {
  const posts = [a,b,c].map((threadId,i)=>({ daemonSeq:i+1, threadOrigin:{direction:'from',threadId,title:'Bundled'} }));
  const calls = [], gate = Promise.withResolvers();
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet:async()=>scope, async threadShow(_,id) { calls.push(id); await gate.promise; return show(id); } },
    primary:()=> 'fixture:assistant', items:()=>posts, visibleItems:()=>posts,
    readBrowse:async()=>rows, getInventory:()=>({}), onChange(){},
  });
  projection.acceptHistory('fixture:assistant',posts.map(item=>({daemon_seq:item.daemonSeq})));
  const pending = projection.request();
  await new Promise(resolve=>setImmediate(resolve));
  projection.browseChanged({kind:'deny',threadId:a});
  assert.equal(projection.labels().has(a),false);
  gate.resolve();
  await pending;
  assert.equal(projection.labels().has(a),false);
  assert.deepEqual(calls,[a,b],'the obsolete queue must stop on denial');
});

test('Home limits off-list lookups to visible inputs without borrowing Reply from a hidden publication', async () => {
  const calls = [];
  const visible = { threadOrigin:{direction:'for',threadIds:[a,c]} };
  const projection = createAssistantThreadLabels({
    cc:{ threadScopeGet:async()=>scope, async threadShow(_,id) { calls.push(id); return show(id); } },
    primary:()=> 'fixture:assistant', items:()=>[visible,input,answer], visibleItems:()=>[visible],
    readBrowse:async()=>rows.filter(row=>row.id===a), getInventory:()=>({}), onChange(){},
  });
  await projection.request();
  assert.deepEqual(calls,[c],'hidden off-list inputs need no lookup');
  assert.equal(projection.labels().get(c)?.writable,false);
});

test('failed supplemental reads cannot rename or remove authorized labels, and leave no Reply grant', async () => {
  const post = { daemonSeq: 10, threadOrigin: { direction: 'from', threadId: c, title: 'Reading plan', colorKey: 'violet' } };
  let mode = 'ready', current = scope;
  const projection = createAssistantThreadLabels({
    primary: () => 'fixture:assistant', items: () => [input, post], getInventory: () => ({}), onChange() {},
    readBrowse: async () => mode === 'list' ? null : rows,
    cc: { threadScopeGet: async () => current, async threadShow(_, id) {
      if (mode === 'timeout') throw Object.assign(new Error('timeout'), {code:'thread_read_timeout'});
      if (mode === 'denied') throw Object.assign(new Error('denied'), {code:'thread_unavailable'});
      return show(id);
    } },
  });
  projection.acceptHistory('fixture:assistant', [{daemon_seq:10}], 2);
  await projection.request();
  assert.equal(projection.labels().get(c).writable, true);
  for (mode of ['timeout', 'list', 'ready']) {
    if (mode === 'ready') current = {...scope, connectionGeneration:'2'};
    await projection.request(true);
    assert.equal(projection.labels().get(c).title, 'Reading plan');
    assert.equal(projection.labels().get(c).hue, 'violet');
    assert.equal(projection.labels().get(c).writable, mode === 'ready');
    assert.deepEqual([...projection.labels().keys()].sort(), [a,b,c]);
  }
  mode = 'denied';
  await projection.request(true);
  assert.equal(projection.labels().has(c), false);
  assert.equal(projection.labels().size, 2);
  current = {...scope, namespace:'d'.repeat(64)};
  await projection.checkScope();
  assert.equal(projection.labels().size, 0);
});

test('both exact denials reach the store when the first withdrawal repaints the list', async () => {
  const stream = 'fixture:assistant';
  let items = [a,b].map((threadId,i)=>({daemonSeq:i+1,threadOrigin:{direction:'from',threadId,title:'Bundled'}}));
  const gate = Promise.withResolvers(), lost = [];
  const projection = createAssistantThreadLabels({
    cc:{threadScopeGet:async()=>scope,async threadShow() {await gate.promise; throw {code:'thread_unavailable'};}},
    primary:()=>stream, items:()=>items, visibleItems:()=>items, readBrowse:async()=>rows,
    getInventory:()=>({}), onChange(){}, onDenied(id) {
      lost.push(id);
      items = items.filter(item=>item.threadOrigin.threadId !== id);
      projection.acceptHistory(stream,[],2);
    },
  });
  projection.acceptHistory(stream,items.map(item=>({daemon_seq:item.daemonSeq})),1);
  const pending = projection.request();
  await new Promise(resolve=>setImmediate(resolve));
  gate.resolve();
  await pending;
  assert.deepEqual(lost.sort(),[a,b]);
  assert.equal(projection.labels().size,0);
});
