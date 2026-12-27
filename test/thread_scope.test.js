'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { approvedPrivateProfile, readThreadScope, createThreadScopeAuthority, createThreadScopeHandler, runScopedThreadOperation } = require('../server/thread_scope');
const { createWsBridge } = require('../server/ws_bridge');

test('profile admission requires canonical explicit config outside an unambiguous release container', t => {
  const temp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'thread-profile-test-')));
  t.after(() => fs.rmSync(temp, { recursive: true, force: true }));
  const root = path.join(temp, 'releases', `${'a'.repeat(40)}-web`, 'app');
  const sibling = path.join(temp, 'releases', `${'b'.repeat(40)}-web`, 'app');
  const privateDir = path.join(temp, 'private');
  fs.mkdirSync(root, { recursive: true }); fs.mkdirSync(sibling, { recursive: true }); fs.mkdirSync(privateDir);
  const profile = path.join(privateDir, 'profile.js'), inApp = path.join(root, 'profile.js'), inSibling = path.join(sibling, 'profile.js');
  for (const file of [profile, inApp, inSibling]) fs.writeFileSync(file, '');
  const check = (configuredPath, selectedPath = configuredPath, appRoot = root) => approvedPrivateProfile({ configuredPath, selectedPath, appRoot });
  assert.equal(check(profile), true); assert.equal(check(inApp), false); assert.equal(check(inSibling), false);
  assert.equal(check(profile, null), false); assert.equal(check(profile, profile, privateDir), false);
  const alias = path.join(privateDir, 'alias.js'); fs.symlinkSync(profile, alias); assert.equal(check(alias), false);
  assert.equal(check(path.relative(process.cwd(), profile)), false);
});

test('private scope reader accepts only a bounded owner-only, exact operator binding', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'thread-scope-test-')); fs.chmodSync(dir, 0o700);
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const profilePath = path.join(dir, 'profile.json'), file = path.join(dir, 'thread-storage-scope.v1.json');
  fs.writeFileSync(profilePath, '{}');
  const args = { profilePath, operatorLogin: 'operator', allowLogins: ['operator'], isPrivateProfile: () => true };
  const write = value => { fs.writeFileSync(file, value, { mode: 0o600 }); fs.chmodSync(file, 0o600); };
  const valid = { version: 1, operator_login: 'operator', namespace: 'a'.repeat(64) };
  write(JSON.stringify(valid)); assert.equal(readThreadScope(args), valid.namespace);
  assert.equal(readThreadScope({ ...args, isPrivateProfile: () => false }), null);
  assert.equal(readThreadScope({ ...args, allowLogins: ['operator', 'other'] }), null);
  assert.equal(readThreadScope({ ...args, operatorLogin: 'other' }), null);
  for (const value of [ { ...valid, version: 2 }, { ...valid, operator_login: 'other' },
    { ...valid, namespace: 'A'.repeat(64) }, { ...valid, extra: true } ]) {
    write(JSON.stringify(value)); assert.equal(readThreadScope(args), null);
  }
  write('{"version":1,"version":1,"operator_login":"operator","namespace":"' + 'a'.repeat(64) + '"}');
  assert.equal(readThreadScope(args), null);
  write('x'.repeat(513)); assert.equal(readThreadScope(args), null);
  write(JSON.stringify(valid)); fs.chmodSync(file, 0o644); assert.equal(readThreadScope(args), null);
  fs.chmodSync(file, 0o600); fs.chmodSync(dir, 0o755); assert.equal(readThreadScope(args), null);
  fs.chmodSync(dir, 0o700); fs.unlinkSync(file); fs.symlinkSync(profilePath, file); assert.equal(readThreadScope(args), null);
});

test('scope is returned only to the requesting socket and not after it is removed', async () => {
  const namespace = 'a'.repeat(64), table = {}, viewers = new WeakMap();
  const bridge = createWsBridge({ table, logger: { warn() {} }, authorizeScopedResponse: () => true });
  const socket = () => ({ frames: [], send(data) { this.frames.push(JSON.parse(data)); } });
  const a = socket(), b = socket(), senderA = bridge.addSocket(a), senderB = bridge.addSocket(b), operator = {};
  viewers.set(senderA, operator); viewers.set(senderB, {});
  const scopeHandler = createThreadScopeHandler({ identityAuth: true, viewerForSender: sender => viewers.get(sender),
    isOperator: viewer => viewer === operator, isAuthorizedSender: sender => bridge.isAuthorizedSender(sender), readScope: () => namespace });
  table['thread-scope:get'] = { mode: 'invoke', handler: scopeHandler };
  await bridge.handleMessage(a, JSON.stringify({ id: 1, method: 'thread-scope:get' }));
  assert.deepEqual(a.frames, [{ id: 1, ok: true, result: { namespace } }]); assert.deepEqual(b.frames, []);
  await bridge.handleMessage(b, JSON.stringify({ id: 2, method: 'thread-scope:get' }));
  assert.deepEqual(b.frames, [{ id: 2, ok: true, result: null }]);
  let release; table['thread-scope:get'].handler = async event => { const value = scopeHandler(event); await new Promise(resolve => { release = resolve; }); return value; };
  const waiting = bridge.handleMessage(a, JSON.stringify({ id: 3, method: 'thread-scope:get' }));
  bridge.removeSocket(a); release(); await waiting;
  assert.equal(a.frames.length, 1);
});

test('scope response is direct, operator-only and requires the current authorized sender', () => {
  const sender = {}, viewer = {}, namespace = 'a'.repeat(64); let authorized = true, identityAuth = true, operator = true;
  const make = () => createThreadScopeHandler({ identityAuth, viewerForSender: candidate => candidate === sender ? viewer : null,
    isOperator: candidate => operator && candidate === viewer, isAuthorizedSender: candidate => authorized && candidate === sender,
    readScope: () => namespace });
  assert.deepEqual(make()({ sender }), { namespace });
  assert.equal(make()({ sender: {} }), null);
  authorized = false; assert.equal(make()({ sender }), null); authorized = true;
  operator = false; assert.equal(make()({ sender }), null); operator = true;
  identityAuth = false; assert.equal(make()({ sender }), null);
  identityAuth = true;
  const stale = createThreadScopeHandler({ identityAuth, viewerForSender: () => viewer, isOperator: () => true,
    isAuthorizedSender: () => authorized, readScope: () => { authorized = false; return namespace; } });
  assert.equal(stale({ sender }), null);
});

test('removal or rotation on an open sender suppresses in-flight scoped results and invalidates the old namespace', async () => {
  const sender = {}, first = 'a'.repeat(64), second = 'b'.repeat(64); let current = first, release, entered;
  const authority = createThreadScopeAuthority({ identityAuth: true, viewerForSender: () => ({}), isOperator: () => true,
    isAuthorizedSender: candidate => candidate === sender, readScope: () => current });
  assert.deepEqual(authority.get({ sender }), { namespace: first });
  const ready = new Promise(resolve => { entered = resolve; });
  const pending = runScopedThreadOperation({ authority, sender, namespace: first, operation: async () => {
    entered(); await new Promise(resolve => { release = resolve; }); return 'private result';
  } });
  await ready; current = null; release(); await assert.rejects(pending, /scope unavailable/);
  assert.equal(authority.isCurrent(sender, first), false);
  current = second; assert.equal(authority.isCurrent(sender, first), false);
  assert.deepEqual(authority.get({ sender }), { namespace: second });
  assert.equal(authority.isCurrent(sender, first), false); assert.equal(authority.isCurrent(sender, second), true);
  await assert.rejects(runScopedThreadOperation({ authority, sender, namespace: second, operation: async () => {
    current = null; throw new Error('private daemon detail');
  } }), error => error.message === 'Thread scope unavailable');
});

test('assistant history associations are scoped to the requesting Web operator and rechecked before return', async () => {
  const table = {}, viewers = new WeakMap(), operator = {};
  const socket = () => ({frames:[],send(data){this.frames.push(JSON.parse(data));}});
  let namespace='a'.repeat(64), release, delayed=false;
  const calls=[];
  let authority;
  const bridge=createWsBridge({table,logger:{warn(){}},authorizeThreadOrigins:event=>{
    const scope=authority.get(event);
    return scope?.namespace ? ()=>authority.isCurrent(event.sender,scope.namespace) : null;
  }});
  authority=createThreadScopeAuthority({identityAuth:true,viewerForSender:sender=>viewers.get(sender),
    isOperator:viewer=>viewer===operator,isAuthorizedSender:sender=>bridge.isAuthorizedSender(sender),readScope:()=>namespace});
  const a=socket(),b=socket();
  viewers.set(bridge.addSocket(a),operator);viewers.set(bridge.addSocket(b),{});
  const evidence=[{daemon_seq:2,raw:{thread_origin:{direction:'from',thread_id:'thr-'+'a'.repeat(32),parent:{stream_id:'assistant:assistant',message_id:'synthetic-parent',daemon_seq:1,preview:'Synthetic private quote'}}}}];
  table['chat-stream:request-stream-events']={mode:'invoke',async handler(_event,args){
    calls.push(args);
    if(delayed)await new Promise(resolve=>{release=resolve;});
    return {ok:true,received:1,...(args.includeThreadOrigins===true&&{originEvents:evidence})};
  }};
  const request=(s,id,optIn=true)=>bridge.handleMessage(s,JSON.stringify({id,method:'chat-stream:request-stream-events',
    args:[{streamId:'assistant:assistant',...(optIn&&{includeThreadOrigins:true})}]}));
  await request(b,1);
  assert.notEqual(calls[0].includeThreadOrigins,true,'nonoperator cannot ask the shared daemon connection for associations');
  assert.deepEqual(b.frames[0].result,{ok:true,received:1});
  await request(a,2);
  assert.equal(calls[1].includeThreadOrigins,true);
  assert.deepEqual(a.frames[0].result.originEvents,evidence);
  assert.equal(b.frames.length,1);
  await request(a,3,false);
  assert.equal(a.frames[1].result.originEvents,undefined);
  delayed=true;
  const pending=request(a,4);
  while(!release)await new Promise(resolve=>setImmediate(resolve));
  namespace='b'.repeat(64);release();await pending;
  assert.deepEqual(a.frames[2].result,{ok:true,received:1},'namespace rotation strips associations but keeps ordinary history');
  release=null;
  const disconnected=request(a,5);
  while(!release)await new Promise(resolve=>setImmediate(resolve));
  bridge.removeSocket(a);release();await disconnected;
  assert.equal(a.frames.length,3,'removed socket receives no late result');
});

test('a bridge with no thread authority never forwards or returns association metadata', async () => {
  const calls=[], socket={frames:[],send(data){this.frames.push(JSON.parse(data));}};
  const bridge=createWsBridge({table:{'chat-stream:request-stream-events':{mode:'invoke',handler(_event,args){
    calls.push(args);return {ok:true,originEvents:[{raw:{thread_origin:{thread_id:'private'}}}]};
  }}},logger:{warn(){}}});
  bridge.addSocket(socket);
  await bridge.handleMessage(socket,JSON.stringify({id:1,method:'chat-stream:request-stream-events',args:[{streamId:'assistant:assistant',includeThreadOrigins:true}]}));
  assert.notEqual(calls[0].includeThreadOrigins,true);
  assert.deepEqual(socket.frames[0].result,{ok:true});
});

test('private origin read must be denied to the nonoperator Web sender, while ordinary history remains available', async t => {
  const { createCcHandlers, createCollector } = require('../main/cc_handlers');
  const client = require('../main/chat_stream_client');
  const frame = require('./fixtures/assistant-thread-origin-wire.json')[6];
  const before = { sessions: client._sessions, events: client._events, send: client.sendCommand, forward: client._forwardFrame };
  const sent = [];
  client._sessions = [{ stream_id: frame.stream_id, session_kind:'assistant_composite', session_generation:frame.session_generation }];
  client.sendCommand = async payload => { sent.push(payload); return structuredClone(frame); };
  client._forwardFrame = () => {};
  t.after(() => { client._sessions = before.sessions; client._events = before.events; client.sendCommand = before.send; client._forwardFrame = before.forward; });
  const collector = createCollector();
  createCcHandlers({CONFIG:{chatStream:{}},chatStreamClient:client,harness:true}).register(collector);
  const viewers = new WeakMap();
  let authority;
  const bridge = createWsBridge({table:collector.table,authorizeScopedResponse:(sender,method,args,result)=>authority.isCurrent(sender,method==='thread-scope:get'?result?.namespace:args[0]),
    authorizeThreadOrigins(event){const scope=authority.get(event);return scope?.namespace?()=>authority.isCurrent(event.sender,scope.namespace):null;}});
  authority = createThreadScopeAuthority({identityAuth:true,viewerForSender:s=>viewers.get(s),isOperator:v=>v==='operator',isAuthorizedSender:s=>bridge.isAuthorizedSender(s),readScope:()=> 'a'.repeat(64)});
  collector.handle('thread-scope:get',authority.get);
  const socket = () => ({frames:[],send(input){this.frames.push(JSON.parse(input));}});
  const operator=socket(), visitor=socket();
  viewers.set(bridge.addSocket(operator),'operator');
  viewers.set(bridge.addSocket(visitor),'visitor');
  const request=async (sock,method,args=[])=>{await bridge.handleMessage(sock,JSON.stringify({id:1,method,args}));return sock.frames.at(-1);};
  assert.equal((await request(visitor,'thread-scope:get')).result,null);
  assert.equal((await request(operator,'thread-scope:get')).result.namespace,'a'.repeat(64));
  const args={streamId:frame.stream_id,includeThreadOrigins:true};
  const allowed=await request(operator,'chat-stream:request-stream-events',[args]);
  assert.ok(allowed.result.originEvents.some(e=>e.raw.thread_origin),'positive control');
  const plain=await request(visitor,'chat-stream:request-stream-events',[{streamId:frame.stream_id}]);
  assert.equal(plain.result.ok,true);
  assert.equal(plain.result.originEvents,undefined);
  const forbidden=await request(visitor,'chat-stream:request-stream-events',[args]);
  assert.notEqual(sent.at(-1).include_thread_origins,true);
  assert.equal(forbidden.result?.originEvents,undefined,'nonoperator cannot receive private origin evidence');
});

test('origin invalidation reaches only a currently authorized Web sender', () => {
  const viewers = new WeakMap();
  let authority, namespace = 'a'.repeat(64);
  const bridge = createWsBridge({table:{}, authorizeThreadOrigins(event) {
    const scope = authority.get(event);
    return scope?.namespace ? () => authority.isCurrent(event.sender, scope.namespace) : null;
  }});
  authority = createThreadScopeAuthority({ identityAuth: true, viewerForSender: sender => viewers.get(sender),
    isOperator: viewer => viewer === 'operator', isAuthorizedSender: sender => bridge.isAuthorizedSender(sender),
    readScope: () => namespace });
  const socket = () => ({frames:[],send(input){this.frames.push(JSON.parse(input));}});
  const operator=socket(), visitor=socket(), sender=bridge.addSocket(operator);
  viewers.set(sender,'operator'); viewers.set(bridge.addSocket(visitor),'visitor');
  const changed={type:'assistant.thread_origins.changed',stream_id:'assistant:assistant'};
  bridge.broadcast('chat-stream:frame', changed);
  assert.deepEqual(operator.frames,[{event:'chat-stream:frame',args:[changed]}]);
  assert.deepEqual(visitor.frames,[]);
  const duty={type:'message.duty',stream_id:'assistant:assistant',message_id:'m',duty:{thread_id:'t',state:'working',revision:1}};
  bridge.broadcast('chat-stream:frame', duty);
  assert.deepEqual(operator.frames.pop(),{event:'chat-stream:frame',args:[duty]});
  assert.deepEqual(visitor.frames,[]);
  const summary={type:'message.summary',stream_id:'thread:t',message_id:'m',summary:{text:'Point.',revision:1}};
  bridge.broadcast('chat-stream:frame', summary);
  assert.deepEqual(operator.frames.pop(),{event:'chat-stream:frame',args:[summary]});
  assert.deepEqual(visitor.frames,[]);
  namespace = null;
  bridge.broadcast('chat-stream:frame', changed);
  bridge.broadcast('chat-stream:frame', summary);
  assert.equal(operator.frames.length,1);
  assert.equal(visitor.frames.length,0);
  const ordinary={type:'chat.event',event:{message_id:'ordinary',text:'Hello'}};
  bridge.broadcast('chat-stream:frame', ordinary);
  assert.deepEqual(visitor.frames,[{event:'chat-stream:frame',args:[ordinary]}]);
  assert.deepEqual(operator.frames.at(-1),visitor.frames[0]);
  const chatSummary={...summary,stream_id:'assistant:assistant'};
  bridge.broadcast('chat-stream:frame', chatSummary);
  assert.deepEqual(visitor.frames.at(-1),{event:'chat-stream:frame',args:[chatSummary]});
});

test('a live Home publication goes once to each reader with evidence only for current authorized sockets', t => {
  const client = new (require('../main/chat_stream_client').constructor)();
  t.after(() => client.destroy());
  const stream = 'fixture:assistant', id = 'thr-' + 'a'.repeat(32);
  const session = { stream_id: stream, session_kind: 'assistant_composite', session_generation: 'one' };
  const event = { ...session, daemon_seq: 12, kind: 'ASSIST_TEXT', message_id: 'p12', text: 'A new post',
    raw: { assistant_composite: true, thread: { title: 'legacy' }, thread_origin: { direction: 'from', thread_id: id,
      title: 'Reading plan', parent: { preview: 'Private preview' } } } };
  const readers = new Map();
  const bridge = createWsBridge({ table: {}, authorizeThreadOrigins({ sender }) {
    const namespace = readers.get(sender);
    return namespace ? Object.assign(() => readers.get(sender) === namespace && bridge.isAuthorizedSender(sender), { namespace }) : null;
  } });
  const open = allowed => {
    const frames = [], socket = { send: value => frames.push(JSON.parse(value).args[0]) };
    const sender = bridge.addSocket(socket);
    if (allowed) readers.set(sender, 'a'.repeat(64));
    return { frames, socket, sender };
  };
  const left = open(true), visitor = open(false), right = open(true);
  client._sessions = [session];
  client._emitFrame = frame => bridge.broadcast('chat-stream:frame', frame);
  const send = (marker = true) => client._forwardFrame({ type: 'chat.event', thread_origins_v1: marker, event });
  client._push(event);
  send();
  const plain = frame => {
    assert.equal(frame.event.text, event.text);
    assert.equal(frame.thread_origins_v1, undefined);
    assert.doesNotMatch(JSON.stringify(frame), /Reading plan|Private preview|legacy|thread_origin|threadOriginNamespace/);
  };
  for (const reader of [left, right]) {
    assert.equal(reader.frames.length, 1);
    assert.equal(reader.frames[0].thread_origins_v1, true);
    assert.deepEqual(reader.frames[0].event.raw.thread_origin, event.raw.thread_origin);
    assert.equal(reader.frames[0].event.raw.thread, undefined);
  }
  assert.equal(visitor.frames.length, 1);
  plain(visitor.frames[0]);
  plain({ event: client._events[0] });
  readers.set(left.sender, 'b'.repeat(64));
  send();
  plain(left.frames[1]);
  assert.equal(right.frames[1].thread_origins_v1, true);
  readers.delete(right.sender);
  send();
  plain(right.frames[2]);
  readers.set(right.sender, 'a'.repeat(64));
  send(false);
  plain(right.frames[3]);
  client._sessions = [{ ...session, session_generation: 'two' }];
  send();
  plain(right.frames[4]);
  client._sessions = [session, { ...session, stream_id: 'fixture:other' }];
  send();
  plain(right.frames[5]);
  bridge.removeSocket(right.socket);
  send();
  assert.equal(right.frames.length, 6);
});

test('atomic history delivers no earlier push and rechecks the reader after the daemon answer', async t => {
  const client = new (require('../main/chat_stream_client').constructor)();
  t.after(() => client.destroy());
  const page = require('./fixtures/assistant-thread-origin-wire.json')[6];
  client._sessions = [{ stream_id: page.stream_id, session_kind: 'assistant_composite', session_generation: page.session_generation }];
  let allowed = true, pending;
  client.requestStreamEventsRaw = () => (pending = Promise.withResolvers()).promise;
  const bridge = createWsBridge({ authorizeThreadOrigins: () => allowed ? () => allowed : null,
    table: { 'chat-stream:request-stream-events': { mode: 'invoke', handler: (event, args) =>
      client.requestStreamEvents(args, frame => event.sender.send('chat-stream:frame', frame)) } } });
  const frames = [], socket = { send: value => frames.push(JSON.parse(value)) };
  bridge.addSocket(socket);
  const read = () => bridge.handleMessage(socket, JSON.stringify({ id: frames.length + 1, method: 'chat-stream:request-stream-events',
    args: [{ streamId: page.stream_id, includeThreadOrigins: true, atomicThreadOrigins: true }] }));
  const first = read();
  pending.resolve(page);
  await first;
  assert.equal(frames.length, 1);
  assert.ok(frames[0].result.originEvents.some(event => event.raw.thread_origin));
  assert.ok(frames[0].result.events.every(event => !event.raw?.thread_origin));
  const second = read();
  allowed = false;
  pending.resolve(page);
  await second;
  assert.equal(frames.length, 2);
  assert.equal(frames[1].result.threadOriginsDenied, true);
  assert.equal(frames[1].result.originEvents, undefined);
  assert.ok(frames[1].result.events.every(event => !event.raw?.thread_origin));
});
