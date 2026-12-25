'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createThreadRpc } = require('../server/thread_rpc');
const { createWsBridge } = require('../server/ws_bridge');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

test('scoped routes require a current same-sender show and preserve explicit request IDs', async () => {
  const first = {}, other = {}, scope = 'a'.repeat(64), frames = [];
  let current = true;
  const authority = { isCurrent: (sender, value) => current && sender === first && value === scope };
  const client = { _ws: {}, sendCommand(payload, prefix, options) {
    options.beforeSend(); frames.push({ payload, prefix, options });
    if (payload.type === 'thread_ledger.thread.show') return Promise.resolve(wire.show);
    return Promise.resolve({ type: `${prefix}.ok`, request_id: payload.request_id, state: 'unknown' });
  } };
  const rpc = createThreadRpc({ client, authority });
  await rpc.list({ sender: first }, scope);
  assert.deepEqual(frames[0].payload, { type: 'thread_ledger.thread.list', include_context: true, overview: true });
  await assert.rejects(rpc.append({ sender: first }, scope, wire.append_request), /authority/);
  await rpc.show({ sender: first }, scope, wire.show.thread_id);
  await assert.rejects(rpc.append({ sender: other }, scope, wire.append_request), /scope/);
  await rpc.append({ sender: first }, scope, wire.append_request);
  const sent = frames.at(-1); assert.equal(sent.options.requestId, wire.append_request.request_id);
  assert.equal(sent.payload.thread_id, wire.show.thread_id);
  await rpc.status({ sender: first }, scope, wire.show.thread_id, wire.append_request.request_id, 'new-read');
  assert.equal(frames.at(-1).options.requestId, 'new-read');
  const previousSocket = client._ws; client._ws = {};
  await assert.rejects(rpc.append({ sender: first }, scope, wire.append_request), /authority/);
  client._ws = previousSocket;
  current = false;
  await assert.rejects(rpc.list({ sender: first }, scope), /scope/);
});

test('same-socket scope guards the direct show and append bridge without broadcasting', async () => {
  const table = {}, scope = 'a'.repeat(64), frames = [], permitted = new WeakSet();
  const authority = { isCurrent: (sender, value) => permitted.has(sender) && value === scope };
  const client = { _ws: {}, sendCommand(payload, prefix, options) { options.beforeSend(); frames.push(payload);
    return Promise.resolve(payload.type === 'thread_ledger.thread.show' ? wire.show
      : { type: `${prefix}.ok`, request_id: payload.request_id, state: 'unknown' }); } };
  const rpc = createThreadRpc({ client, authority });
  for (const method of ['show', 'append']) table[`thread-ledger:${method}`] = { mode: 'invoke', handler: rpc[method] };
  const bridge = createWsBridge({ table, logger: { warn() {} },
    authorizeScopedResponse: (sender, _method, args) => authority.isCurrent(sender, args[0]) });
  const socket = () => ({ frames: [], send(raw) { this.frames.push(JSON.parse(raw)); } });
  const a = socket(), b = socket(), sender = bridge.addSocket(a); bridge.addSocket(b); permitted.add(sender);
  await bridge.handleMessage(a, JSON.stringify({ id: 1, method: 'thread-ledger:show', args: [scope, wire.show.thread_id] }));
  await bridge.handleMessage(a, JSON.stringify({ id: 2, method: 'thread-ledger:append', args: [scope, wire.append_request] }));
  assert.equal(a.frames[0].result.thread_id, wire.show.thread_id); assert.equal(a.frames[1].result.state, 'unknown');
  assert.deepEqual(b.frames, []); assert.equal(frames.filter(frame => frame.type === 'thread_ledger.thread.append.v1').length, 1);
  await bridge.handleMessage(b, JSON.stringify({ id: 3, method: 'thread-ledger:show', args: [scope, wire.show.thread_id] }));
  assert.equal(b.frames[0].ok, false);
});

test('late show and changed scope cannot authorize a stale destination or expose a late result', async () => {
  const sender = {}, scope = 'a'.repeat(64); let current = true, resolve;
  const authority = { isCurrent: (candidate, value) => current && candidate === sender && value === scope };
  const client = { _ws: {}, sendCommand(_payload, _prefix, options) { options.beforeSend(); return new Promise(done => { resolve = done; }); } };
  const rpc = createThreadRpc({ client, authority });
  const pending = rpc.show({ sender }, scope, wire.show.thread_id);
  current = false; resolve(wire.show); await assert.rejects(pending, /scope/);
  current = true;
  await assert.rejects(rpc.append({ sender }, scope, wire.append_request), /authority/);
});

test('passive timeline and status requests have bounded daemon waits', async () => {
  const calls = [], scope = 'a'.repeat(64), sender = {};
  const rpc = createThreadRpc({ authority: { isCurrent: () => true }, client: {
    sendCommand(payload, prefix, options) { calls.push({ payload, options }); return Promise.resolve({}); },
  } });
  await rpc.timeline({ sender }, scope, 'thread', null);
  await rpc.status({ sender }, scope, 'thread', 'send-id', 'lookup-id');
  assert.deepEqual(calls.map(c => c.options.timeoutMs), [10000, 10000]);
  assert.equal(calls[1].options.requestId, 'lookup-id');
});

test('V2 is opt-in on the daemon wire and cannot borrow a V1, other sender or replaced connection grant', async t => {
  const singleton = require('../main/chat_stream_client');
  const client = new singleton.constructor(), sender = {}, other = {}, scope = 'a'.repeat(64), sent = [];
  client.connected = true;
  client._ws = { readyState: 1, send: raw => sent.push(JSON.parse(raw)), terminate() {} };
  t.after(() => client.destroy());
  const rpc = createThreadRpc({ client, authority: { isCurrent: (_, value) => value === scope } });
  const id = wire.show.thread_id;
  const frame = { type: 'thread_ledger.thread.append.v2', thread_id: id, request_id: 'record', input: '  exact\nbody  ' };
  const show = { ...wire.show, append_protocol: 'composite_v2', append_target: null, lead_qualifies: false, lead: null };
  function respond(data) {
    const request = sent.at(-1);
    assert.equal(client._handleCommandResponse({ type: request.type + '.ok', request_id: request.request_id, ...data }), true);
  }
  const legacy = rpc.show({ sender }, scope, id);
  assert.equal('append_protocol' in sent.at(-1), false);
  respond(wire.show); await legacy;
  await assert.rejects(rpc.append({ sender }, scope, frame), /authority/);
  const detail = rpc.show({ sender }, scope, id, 'composite_v2');
  assert.equal(sent.at(-1).append_protocol, 'composite_v2');
  assert.equal(sent.at(-1).include_context, true);
  respond(show); await detail;
  await assert.rejects(rpc.append({ other }, scope, frame), /authority/);
  await assert.rejects(rpc.append({ sender }, scope, wire.append_request), /authority/);
  await assert.rejects(rpc.append({ sender }, scope, { ...frame, retry_of: 'old' }), /Invalid/);
  await assert.rejects(rpc.append({ sender }, scope, { ...frame, expected_lead: wire.show.append_target }), /Invalid/);
  const saving = rpc.append({ sender }, scope, frame);
  assert.deepEqual(sent.at(-1), frame);
  respond({ state: 'saved', dispatch_id: 'route', thread_id: id });
  assert.equal((await saving).state, 'saved');
  const lookup = rpc.statusV2({ sender }, scope, id, 'record', 'read');
  assert.deepEqual(sent.at(-1), { type: 'thread_ledger.thread.append.status.v2', thread_id: id,
    request_id: 'read', original_request_id: 'record' });
  respond({ state: 'answered', dispatch_id: 'route', thread_id: id, original_request_id: 'record' });
  await lookup;
  const page = rpc.pending({ sender }, scope, id, 'page', 8);
  assert.deepEqual(sent.at(-1), { type: 'thread_ledger.thread.pending.v2', thread_id: id,
    request_id: 'page', after_key: 8 });
  respond({ pending: [], next_key: null, thread_id: id }); await page;
  assert.throws(() => rpc.pending({ sender }, scope, id, 'page', 0), /Invalid/);
  assert.throws(() => rpc.statusV2({ sender }, scope, id, 'record', 'record'), /separate/);
  client._socketGeneration++;
  await assert.rejects(rpc.append({ sender }, scope, frame), /authority/);
  assert.equal(sent.filter(item => item.type === frame.type).length, 1);
});

test('show completed across a daemon reconnect cannot grant a V2 append', async () => {
  const sender = {}, scope = 'a'.repeat(64), id = wire.show.thread_id;
  let resolve;
  const client = { _ws: {}, _socketGeneration: 1, sendCommand(_payload, _prefix, options) {
    options.beforeSend(); return new Promise(done => { resolve = done; });
  } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: () => true } });
  const reading = rpc.show({ sender }, scope, id, 'composite_v2');
  client._socketGeneration++;
  resolve({ ...wire.show, append_protocol: 'composite_v2', append_target: null });
  await assert.rejects(reading, /unavailable/);
});

test('promise read is scoped and passes exactly one destination', async () => {
  const sender = {};
  let allowed = true;
  const rpc = createThreadRpc({ authority: { isCurrent: () => allowed },
    client: { sendCommand: async payload => payload } });
  assert.deepEqual(await rpc.checkins({ sender }, 'ns', 'thread', 'first'),
    { type: 'assistant.owed.checkins', thread_id: 'first' });
  assert.deepEqual(await rpc.checkins({ sender }, 'ns', 'home', 'primary'),
    { type: 'assistant.owed.checkins', home_stream_id: 'primary' });
  assert.throws(() => rpc.checkins({ sender }, 'ns', 'unknown', 'first'));
  allowed = false;
  await assert.rejects(rpc.checkins({ sender }, 'ns', 'home', 'primary'));
});

test('only advertised scoped thread starts accept an empty picker request and preserve its identity', async () => {
  const sender = {}, scope = 'a'.repeat(64), frames = [];
  const client = { _ws: {}, _socketGeneration: 1, sendCommand(frame, prefix, options) {
    options.beforeSend();
    frames.push({frame, options});
    return Promise.resolve({ type:prefix + '.ok', chat_spawn:true, request_id:frame.request_id });
  } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: () => true } });
  const frame = { type:'thread_ledger.thread.spawn', request_id:'spawn:fixture', host:'local', provider:'codex',
    model:'example', effort:'high', catalog_version:'v1', resolution_source:'explicit_override' };
  await assert.rejects(rpc.spawn({sender}, scope, frame), /unavailable/);
  await rpc.list({sender}, scope);
  for (const extra of [{input:'hello'}, {thread_id:'another'}, {host:''}, {request_id:null}])
    await assert.rejects(rpc.spawn({sender}, scope, {...frame,...extra}), /Invalid/);
  await rpc.spawn({sender}, scope, frame);
  assert.deepEqual(frames.at(-1).frame, frame);
  assert.equal(frames.at(-1).options.requestId, frame.request_id);
  assert.ok(frames.at(-1).options.timeoutMs > 25000);
  client._socketGeneration++;
  await assert.rejects(rpc.spawn({sender}, scope, frame), /unavailable/);
  assert.equal(frames.length, 2);
});

test('only browsing requests open plus attention, audit readers still get the original overview', async () => {
  const frames = [];
  const rpc = createThreadRpc({ client: { _ws: {}, sendCommand(payload) {
    frames.push(payload); return Promise.resolve({ type: payload.type + '.ok' });
  } }, authority: { isCurrent: () => true } });
  const sender = {};
  await rpc.list({ sender }, 'scope', 'open_attention');
  await rpc.list({ sender }, 'scope');
  assert.deepEqual(frames[0], { ...frames[1], view: 'open_attention' });
  assert.equal(Object.hasOwn(frames[1], 'view'), false);
});

test('only a local read deadline on the same authorized connection is transient', async t => {
  const client = new (require('../main/chat_stream_client').constructor)();
  const scope = 'a'.repeat(64), replies = [];
  let authorized = true, action;
  client.connected = true;
  client._ws = { readyState: 1, terminate() {}, send(raw) { action?.(JSON.parse(raw)); } };
  t.after(() => client.destroy());
  const send = client.sendCommand.bind(client);
  client.sendCommand = (payload, prefix, options) => send(payload, prefix, { ...options, timeoutMs: 20 });
  const authority = { isCurrent: (_, ns) => authorized && ns === scope };
  const rpc = createThreadRpc({ client, authority });
  const bridge = createWsBridge({ table: { 'thread-ledger:timeline': { mode: 'invoke', handler: rpc.timeline } },
    authorizeScopedResponse: (sender, method, args) => authority.isCurrent(sender, args[0]) });
  const socket = { send: raw => replies.push(JSON.parse(raw)) };
  bridge.addSocket(socket);
  const keepAlive = setInterval(() => {}, 1000);
  t.after(() => clearInterval(keepAlive));
  async function read(onSend) {
    action = onSend;
    await bridge.handleMessage(socket, JSON.stringify({ id: replies.length + 1, method: 'thread-ledger:timeline',
      args: [scope, wire.show.thread_id, null] }));
    return replies.at(-1).error.code;
  }
  assert.equal(await read(packet => queueMicrotask(() => client._handleCommandResponse({
    type: packet.type + '.error', request_id: packet.request_id, error: 'timed_out',
  }))), 'thread_unavailable', 'daemon error is never a local deadline');
  assert.equal(await read(() => { client._socketGeneration++; }), 'thread_unavailable');
  assert.equal(await read(() => { authorized = false; }), 'thread_unavailable');
  authorized = true;
  assert.equal(await read(), 'thread_read_timeout');
});

test('passive lists never grant or restore opening permission and a denial retires it', async () => {
  const sender = {}, scope = 'scope', event = { sender };
  const list = { type: 'thread_ledger.thread.list.ok', chat_spawn: true, start_protocol: 'composite_v2' };
  let reply = list, current = true, starts = 0;
  const client = { _ws: {}, _socketGeneration: 1, async sendCommand(frame, prefix, options) {
    options.beforeSend();
    if (frame.type === 'thread_ledger.thread.list') {
      assert.deepEqual(frame, { type: 'thread_ledger.thread.list', include_context: true, overview: true, view: 'open_attention' });
      return reply;
    }
    starts++;
    return { type: prefix + '.ok', request_id: frame.request_id };
  } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: (s, ns) => current && s === sender && ns === scope } });
  const spawn = () => rpc.spawn(event, scope, { type: 'thread_ledger.thread.spawn', request_id: 'choice',
    host: 'local', provider: 'codex', model: 'example', effort: 'high', catalog_version: 'v1', resolution_source: 'explicit_override' });
  const poll = () => rpc.list(event, scope, 'open_attention', 'refresh');
  const open = () => rpc.list(event, scope, 'open_attention');
  await poll();
  await assert.rejects(spawn(), /unavailable/);
  await open();
  let release;
  reply = new Promise(resolve => { release = resolve; });
  const late = poll();
  await spawn();
  reply = { type: list.type, threads: [] };
  await poll();
  release(list); await late;
  await assert.rejects(spawn(), /unavailable/);
  reply = list; await poll();
  await assert.rejects(spawn(), /unavailable/);
  await open();
  current = false;
  await assert.rejects(poll(), /scope/);
  current = true;
  await assert.rejects(spawn(), /unavailable/);
  await open();
  client._socketGeneration++;
  await poll();
  await assert.rejects(spawn(), /unavailable/);
  assert.equal(starts, 1);
});

test('passive contextual show preserves only the captured append grant without changing the daemon request', async () => {
  const sender = {}, other = {}, scope = 'a'.repeat(64), id = wire.show.thread_id, frames = [];
  let reply = wire.show, namespace = scope;
  const client = { _ws: {}, _socketGeneration: 1, async sendCommand(frame, prefix, options) {
    options.beforeSend(); frames.push(frame);
    if (frame.type === 'thread_ledger.thread.show') return reply;
    return { type: prefix + '.ok', request_id: frame.request_id };
  } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: (s, ns) => [sender, other].includes(s) && ns === namespace } });
  const active = (s = sender) => rpc.show({ sender: s }, namespace, id, 'composite_v2');
  const passive = (s = sender) => rpc.show({ sender: s }, namespace, id, 'composite_v2', 'refresh');
  const append = (s = sender) => rpc.append({ sender: s }, namespace, wire.append_request);
  const first = await passive();
  assert.equal(first.append_protocol, undefined);
  assert.equal(first.append_target, null);
  await assert.rejects(append(), /authority/);
  await active();
  const activeFrame = frames.at(-1);
  let resolve;
  reply = new Promise(done => { resolve = done; });
  const pending = passive();
  assert.deepEqual(frames.at(-1), activeFrame, 'passive mode is local to the Web bridge');
  await append(); // The display read is outstanding while Send reaches the bridge.
  resolve(wire.show); assert.deepEqual((await pending).append_target, wire.show.append_target);
  await append();
  reply = wire.show;
  await passive(other); await assert.rejects(append(other), /authority/);
  // A late denial cannot retire a grant established by a newer active show.
  let reject;
  reply = new Promise((_, fail) => { reject = fail; });
  const late = passive(); const failed = assert.rejects(late, /withdrawn/);
  reply = wire.show; await active();
  reject(Object.assign(new Error('withdrawn'), { error_code: 'thread_ledger_unauthorized' }));
  await failed; await append();
  // A current changed append destination retires the old grant without granting the new one.
  reply = { ...wire.show, append_target: { stream_id: 'fixture:other', generation: 'next' } };
  assert.equal((await passive()).append_target, null);
  await assert.rejects(append(), /authority/);
  reply = wire.show; await passive(); await assert.rejects(append(), /authority/);
  await active();
  reply = Promise.reject(Object.assign(new Error('withdrawn'), { error_code: 'thread_ledger_unauthorized' }));
  await assert.rejects(passive(), /withdrawn/);
  await assert.rejects(append(), /authority/);
  reply = wire.show; await active();
  reply = new Promise(done => { resolve = done; });
  const oldScope = passive(); const refused = assert.rejects(oldScope, /scope/);
  namespace = 'b'.repeat(64); reply = wire.show; await active();
  resolve(wire.show); await refused; await append();
  assert.equal(frames.filter(frame => frame.type === wire.append_request.type).length, 4);
});

test('passive contextual show cannot extend media, closed revisions or a reconnected grant', async () => {
  const sender = {}, scope = 'scope', id = wire.show.thread_id;
  const record = { ...wire.show, append_protocol: 'composite_v2', append_target: null, media_protocol: 'thread_media_v1' };
  const frame = { type: 'thread_ledger.thread.append.v2', thread_id: id, request_id: 'record', input: 'Synthetic input' };
  let reply = record, resolve;
  const client = { _ws: {}, _socketGeneration: 1, async sendCommand(payload, prefix, options) {
    options.beforeSend(); return payload.type === 'thread_ledger.thread.show' ? reply : { type: prefix + '.ok' };
  } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: () => true } });
  const read = mode => rpc.show({ sender }, scope, id, 'composite_v2', mode);
  const append = () => rpc.append({ sender }, scope, frame);
  await read(); await read('refresh'); await append();
  reply = { ...record, media_protocol: undefined }; await read('refresh'); await assert.rejects(append(), /authority/);
  reply = record; await read();
  reply = new Promise(done => { resolve = done; });
  const pending = read('refresh'); const rejected = assert.rejects(pending, /unavailable/);
  client._socketGeneration++; resolve(record); await rejected;
  await assert.rejects(append(), /authority/);
  const closed = { ...record, state: 'finished', append_protocol: undefined, closed_protocol: 'composite_v2', revision: 'original' };
  reply = closed; await read();
  reply = { ...closed, revision: 'new' }; const result = await read('refresh');
  assert.equal(result.closed_protocol, undefined);
  const closedInput = { ...frame, closed_decision: { route: 'reopen', expected_revision: 'original' } };
  await assert.rejects(rpc.append({ sender }, scope, closedInput), /authority/);
});

test('only a changed revision is marked as a conflict', async () => {
  const sender = {}, scope = 'scope', id = wire.show.thread_id;
  let code = 'thread_revision_conflict';
  const finished = { ...wire.show, state: 'finished', append_protocol: undefined, append_target: null,
    closed_protocol: 'composite_v2', revision: 'one' };
  const client = { _ws: {}, _socketGeneration: 1, async sendCommand(payload, prefix, options) {
    options.beforeSend();
    if (payload.type === 'thread_ledger.thread.show') return finished;
    throw { type: prefix + '.error', thread_id: id, request_id: payload.request_id, error_code: code, error: 'internal detail' };
  } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: () => true } });
  const frame = request_id => ({ type: 'thread_ledger.thread.append.v2', thread_id: id, request_id, input: 'Words',
    closed_decision: { route: 'reopen', expected_revision: 'one' } });
  const append = async request_id => {
    await rpc.show({ sender }, scope, id, 'composite_v2');
    return rpc.append({ sender }, scope, frame(request_id));
  };
  await assert.rejects(rpc.append({}, scope, frame('first')), /authority/);
  await assert.rejects(rpc.append({ sender }, scope, frame('first')), /authority/);
  const refusal = request_id => ({ type: 'thread_ledger.thread.append.v2.error', thread_id: id, request_id, refused: true });
  assert.deepEqual(await append('first'), { ...refusal('first'), conflict: true });
  for (code of ['thread_evolution_disabled', 'thread_transition_invalid', 'thread_not_found'])
    assert.deepEqual(await append(code), refusal(code));
});

test('supplemental status, exact source and question reads are scoped, bounded and leave append lookups separate', async () => {
  const sender = {}, other = {}, scope = 'a'.repeat(64), frames = [];
  const client = { sendCommand(payload, prefix, options) { options.beforeSend(); frames.push({ payload, prefix, requestId: options.requestId }); return Promise.resolve({}); } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: (candidate, namespace) => candidate === sender && namespace === scope } });
  const key = ['2026-01-01T00:00:00Z', 'request', 'direct_message', 'example:chat'];
  await rpc.threadSummary({ sender }, scope, 'thread', 'summary', 6, true);
  await rpc.threadSource({ sender }, scope, 'thread', 'source', key);
  await rpc.threadQuestion({ sender }, scope, 'question', 'review');
  await rpc.timeline({ sender }, scope, 'thread', null, true);
  assert.deepEqual(frames.map(frame => frame.payload), [
    { type: 'thread_ledger.thread.status', thread_id: 'thread', request_id: 'summary', before: 6, decisions: true },
    { type: 'thread_ledger.timeline', thread: 'thread', full: true, anchor_key: key, limit: 1, request_id: 'source' },
    { type: 'prompt.status', question_id: 'question', request_id: 'review' },
    { type: 'thread_ledger.timeline', thread: 'thread', full: true, include_milestones: true },
  ]);
  assert.deepEqual(frames.slice(0, 3).map(frame => frame.requestId), ['summary', 'source', 'review']);
  assert.throws(() => rpc.threadSummary({ sender }, scope, 'thread', 'req', -1), /unavailable/);
  assert.throws(() => rpc.threadSource({ sender }, scope, 'thread', 'req', ['bad']), /unavailable/);
  await assert.rejects(rpc.threadQuestion({ sender: other }, scope, 'question', 'req'), /scope/);
  assert.equal(frames.length, 4);
});

test('every scoped thread read requires its requesting sender and rejects an in-flight namespace change', async () => {
  const owner={}, visitor={}, scope='a'.repeat(64), id=wire.show.thread_id;
  const key=wire.timeline.next_key;
  let valid=true, resolve, writes=0;
  const client={_ws:{},_socketGeneration:1,sendCommand(payload,prefix,options) {
    options.beforeSend();writes++;
    return new Promise(done=>{resolve=()=>done({type:prefix+'.ok',request_id:options.requestId,private:'synthetic scoped evidence'});});
  }};
  const rpc=createThreadRpc({client,authority:{isCurrent:(sender,namespace)=>valid&&sender===owner&&namespace===scope}});
  const reads=[
    ['list',[]], ['list',['open_attention','refresh']],
    ['show',[id,'composite_v2']], ['show',[id,'composite_v2','refresh']],
    ['timeline',[id,null,true]], ['threadSummary',[id,'summary',null,false]],
    ['threadSource',[id,'source',key]], ['threadQuestion',['question','question-read']],
    ['checkins',['thread',id]], ['checkins',['home','assistant:assistant']],
    ['homeResolve',[id,null,key]], ['homeHistory',[id,null,key]],
    ['status',[id,'original','status']], ['statusV2',[id,'original','status-v2']],
    ['pending',[id,'pending']], ['startStatus',['original','start-status']],
  ];
  for(const [method,args] of reads) {
    valid=true;
    const before=writes;
    await assert.rejects(Promise.resolve().then(()=>rpc[method]({sender:visitor},scope,...args)),/scope/);
    assert.equal(writes,before,method+' visitor must not reach the shared daemon');
    valid=true;resolve=null;
    const pending=Promise.resolve().then(()=>rpc[method]({sender:owner},scope,...args));
    const rejected=assert.rejects(pending,/scope|unavailable/);
    while(!resolve)await new Promise(done=>setImmediate(done));
    valid=false;resolve();await rejected;
    assert.equal(writes,before+1,method+' old authorized read cannot return after scope loss');
  }
});

test('passive exact show exposes a reply route fact for the assistant without granting saved-thread append', async () => {
  const sender={},scope='a'.repeat(64),id=wire.show.thread_id;
  const { replyRoute }=require('../renderer/next/assistant_thread_labels');
  const record={...wire.show,append_protocol:'composite_v2',append_target:null};
  let response=record;
  const writes=[];
  const client={_ws:{},_socketGeneration:1,async sendCommand(payload,prefix,options){
    options.beforeSend();writes.push(payload.type);
    return payload.type==='thread_ledger.thread.show'?response:{type:prefix+'.ok'};
  }};
  const rpc=createThreadRpc({client,authority:{isCurrent:(s,value)=>s===sender&&value===scope}});
  const read=()=>rpc.show({sender},scope,id,'composite_v2','refresh');
  const input={type:'thread_ledger.thread.append.v2',thread_id:id,request_id:'reply',input:'fixture'};
  const passive=await read();
  assert.equal(passive.append_protocol,undefined);
  assert.equal(passive.append_target,null);
  assert.deepEqual(replyRoute(passive,id),{kind:'record'},'the label can show a proven destination without a write grant');
  await assert.rejects(rpc.append({sender},scope,input),/authority/);
  await rpc.show({sender},scope,id,'composite_v2');
  await rpc.append({sender},scope,input);
  assert.equal(writes.filter(type=>type===input.type).length,1);
  response={...record,state:'finished'};
  assert.equal(replyRoute(await read(),id),null);
  await assert.rejects(rpc.append({sender},scope,input),/authority/);
  response=wire.show;
  const legacy=await read();
  assert.equal(legacy.append_target,null);
  assert.deepEqual(replyRoute(legacy,id),{kind:'append',binding:wire.show.append_target});
  await assert.rejects(rpc.append({sender},scope,wire.append_request),/authority/);
});
