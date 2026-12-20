'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const singleton = require('../main/chat_stream_client');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const { prepareThreadAppend, createThreadStatusPreparer } = require('../renderer/next/thread_commands');
const { decodeThreadAppendStatus, threadTurnDisplayState } = require('../pentacle-chat-core/src/services/threadTimeline.ts');
const intent = () => ({ thread_id: wire.append_request.thread_id, request_id: wire.append_request.request_id,
  input: wire.append_request.input, expected_lead: { ...wire.append_request.expected_lead } });

test('append preparation binds fresh v1 target and snapshots exact text and identity', () => {
  const draft = intent(), command = prepareThreadAppend(draft, wire.show, true);
  assert.deepEqual(command.payload, wire.append_request);
  assert.equal(command.options.requestId, draft.request_id);
  draft.input = 'changed'; draft.expected_lead.generation = 'changed';
  assert.deepEqual(command.payload, wire.append_request);
  assert.equal(Object.isFrozen(command.payload.expected_lead), true);
  assert.throws(() => prepareThreadAppend(intent(), wire.show, false), /unavailable/);
  assert.throws(() => prepareThreadAppend(intent(), wire.stale_show, true), /unavailable/);
  assert.throws(() => prepareThreadAppend(intent(), { ...wire.show, append_protocol: undefined }, true), /unavailable/);
  assert.throws(() => prepareThreadAppend(intent(), { ...wire.show, merged_into: 'other', canonical_thread_id: 'other' }, true), /unavailable/);
  assert.throws(() => prepareThreadAppend({ ...intent(), retry_of: 'old' }, wire.show, true), /Invalid/);
});

test('actual serialized append frames pin the same request ID across reconnect', async t => {
  const client = new singleton.constructor(), sent = [];
  client.connected = true; client._ws = { readyState: 1, send: raw => sent.push(JSON.parse(raw)), terminate() {} };
  t.after(() => client.destroy());
  const command = prepareThreadAppend(intent(), wire.show, true);
  const first = client.sendCommand(command.payload, command.prefix, command.options);
  client._rejectPending('Stream disconnected'); await assert.rejects(first);
  client._ws = { readyState: 1, send: raw => sent.push(JSON.parse(raw)), terminate() {} }; client.connected = true;
  const retry = client.sendCommand(command.payload, command.prefix, command.options);
  assert.deepEqual(sent, [wire.append_request, wire.append_request]);
  const reply = { ...wire.append }; assert.equal(client._handleCommandResponse(reply), true);
  assert.deepEqual(await retry, reply);
});

test('each read uses a distinct correlation, carries no body, and validates both echoes', () => {
  let n = 0; const prepare = createThreadStatusPreparer(() => `read-${++n}`), draft = intent();
  const first = prepare(draft), second = prepare(draft);
  assert.equal(first.options.requestId, first.payload.request_id);
  assert.notEqual(first.payload.request_id, second.payload.request_id);
  assert.equal(first.payload.original_request_id, draft.request_id);
  assert.equal(Object.hasOwn(first.payload, 'input'), false);
  const response = { type: 'thread_ledger.thread.append.status.ok', thread_id: draft.thread_id,
    request_id: first.payload.request_id, original_request_id: draft.request_id, state: 'unknown' };
  const decoded = decodeThreadAppendStatus(response, draft.thread_id, first.payload.request_id, draft.request_id);
  assert.ok(decoded); assert.equal(threadTurnDisplayState(decoded), 'pending');
  assert.equal(decodeThreadAppendStatus({ ...response, original_request_id: 'other' }, draft.thread_id, first.payload.request_id, draft.request_id), null);
  const collision = createThreadStatusPreparer(() => draft.request_id);
  assert.throws(() => collision(draft), /new/);
  const repeated = createThreadStatusPreparer(() => 'read-same'); repeated(draft);
  assert.throws(() => repeated(draft), /new/);
});

test('status reads serialize distinct IDs and retain original request and thread', async t => {
  const client = new singleton.constructor(), sent = [];
  client.connected = true; client._ws = { readyState: 1, send: raw => sent.push(JSON.parse(raw)), terminate() {} };
  t.after(() => client.destroy());
  let n = 0; const prepare = createThreadStatusPreparer(() => `read-wire-${++n}`), draft = intent();
  const first = prepare(draft), second = prepare(draft);
  const p1 = client.sendCommand(first.payload, first.prefix, first.options);
  const p2 = client.sendCommand(second.payload, second.prefix, second.options);
  assert.equal(sent.length, 2);
  assert.deepEqual(sent.map(frame => [frame.type, frame.thread_id, frame.original_request_id, frame.request_id]), [
    ['thread_ledger.thread.append.status', draft.thread_id, draft.request_id, 'read-wire-1'],
    ['thread_ledger.thread.append.status', draft.thread_id, draft.request_id, 'read-wire-2'],
  ]);
  for (const frame of sent) {
    const response = { type: 'thread_ledger.thread.append.status.ok', thread_id: frame.thread_id,
      original_request_id: frame.original_request_id, request_id: frame.request_id, state: 'unknown' };
    assert.equal(client._handleCommandResponse(response), true);
  }
  const [r1, r2] = await Promise.all([p1, p2]);
  assert.ok(decodeThreadAppendStatus(r1, draft.thread_id, 'read-wire-1', draft.request_id));
  assert.ok(decodeThreadAppendStatus(r2, draft.thread_id, 'read-wire-2', draft.request_id));
});

test('retry command requires explicit matching not-delivered evidence and preserves original route', () => {
  const original = intent();
  const retry = { ...original, request_id: 'retry-1', retry_of: original.request_id };
  const status = { type: 'thread_ledger.thread.append.status.ok', thread_id: original.thread_id,
    request_id: 'read-retry', original_request_id: original.request_id, state: 'not_delivered', dispatch_id: 'dispatch-1' };
  const evidence = { confirmed: true, statusRequestId: 'read-retry', dispatchId: 'dispatch-1', response: status };
  const command = prepareThreadAppend(retry, wire.show, true, evidence);
  assert.equal(command.payload.retry_of, original.request_id);
  assert.equal(command.payload.request_id, 'retry-1');
  assert.equal(command.payload.input, original.input);
  assert.deepEqual(command.payload.expected_lead, original.expected_lead);
  for (const bad of [
    { ...evidence, confirmed: false }, { ...evidence, dispatchId: 'other' },
    { ...evidence, response: { ...status, state: 'unknown', dispatch_id: undefined } },
    { ...evidence, response: { ...status, state: 'failed_after_delivery' } },
    { ...evidence, response: { ...status, original_request_id: 'other' } },
  ]) assert.throws(() => prepareThreadAppend(retry, wire.show, true, bad), /retry evidence/);
});
