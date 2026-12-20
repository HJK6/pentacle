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
