'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const singleton = require('../main/chat_stream_client');

test('thread read requests carry the selected thread, full history and cursor on the actual wire', async t => {
  const client = new singleton.constructor(), sent = [];
  client.connected = true;
  client._ws = { readyState: 1, send: raw => sent.push(JSON.parse(raw)), terminate() {} };
  t.after(() => client.destroy());
  const cursor = ['2026-01-01T00:00:00Z', 'id', 'direct_reply', 'seat'];
  const pending = client.threadTimeline('thread-a', cursor);
  assert.equal(sent.length, 1);
  assert.deepEqual({ ...sent[0], request_id: undefined }, {
    type: 'thread_ledger.timeline', thread: 'thread-a', full: true, after_key: cursor, request_id: undefined,
  });
  assert.ok(sent[0].request_id);
  cursor[1] = 'changed';
  assert.equal(sent[0].after_key[1], 'id');
  const response = { type: 'thread_ledger.timeline.ok', request_id: sent[0].request_id,
    entries: [], next_key: null };
  assert.equal(client._handleCommandResponse(response), true);
  assert.strictEqual(await pending, response);
});

test('thread list and show request explicit context without inventing an append target', async () => {
  const client = new singleton.constructor(), sent = [];
  client.sendCommand = async (...args) => { sent.push(args); return { type: 'fixture.ok' }; };
  await client.threadList(); await client.threadShow('thread-a');
  assert.deepEqual(sent[0][0], { type: 'thread_ledger.thread.list', include_context: true, overview: true });
  assert.deepEqual(sent[1][0], { type: 'thread_ledger.thread.show', thread_id: 'thread-a', include_context: true });
  assert.throws(() => client.threadShow(''), /threadId/);
  assert.throws(() => client.threadTimeline('thread-a', ['bad']), /cursor/);
});
