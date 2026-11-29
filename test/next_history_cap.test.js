'use strict';

// Every desktop history read is bounded: a daemon page holds 8 events, so a
// 500-event read is 63 pages on the single history worker after a restart.

const assert = require('node:assert/strict');
const test = require('node:test');
const { requestOlderHistory } = require('../renderer/chat_events_lazy');
const client = require('../main/chat_stream_client');

function stubDaemon(t, events = () => []) {
  const sent = [];
  const original = client.sendCommand;
  client.sendCommand = async payload => { sent.push(payload); return { events: events(payload), complete: true }; };
  t.after(() => { client.sendCommand = original; });
  return sent;
}

test('main caps every history read at 64 events, including one with no limit', async t => {
  const sent = stubDaemon(t);
  await client.requestStreamEvents({ streamId: 'a:1' });
  await client.requestStreamEvents({ streamId: 'a:1', limit: 500, beforeDaemonSeq: 900 });
  await client.requestStreamEvents({ streamId: 'a:1', limit: 64 });
  await client.requestStreamEvents({ streamId: 'a:1', limit: 1 });
  assert.deepEqual(sent.map(payload => payload.limit), [64, 64, 64, 1], 'a tab on old script asks with no limit or 500');
});

test('a capped read is exhausted only when it returns fewer than the 64 it asked for', async t => {
  const page = n => Array.from({ length: n }, (_, i) => ({ stream_id: 'a:1', daemon_seq: 10000 + i }));
  let size = 64;
  stubDaemon(t, () => page(size));
  const full = await client.requestStreamEvents({ streamId: 'a:1', limit: 500, beforeDaemonSeq: 20000 });
  assert.equal(full.exhausted, false, 'a full 64-event page is not the history start');
  size = 20;
  const short = await client.requestStreamEvents({ streamId: 'a:1', beforeDaemonSeq: 20000 });
  assert.equal(short.exhausted, true);
});

test('older history is read 64 events at a time', async () => {
  const calls = [];
  const state = { connected: true, historyPaging: { 'a:1': { cursor: 900, exhausted: false, loading: false, paged: false } } };
  const cc = { requestStreamEvents: async args => { calls.push(args); return { ok: true, received: 20, nextBeforeDaemonSeq: 880, exhausted: true }; } };
  await requestOlderHistory(state, 'a:1', cc, { warn() {} }, { hasNewRows: () => true });
  assert.deepEqual(calls, [{ streamId: 'a:1', beforeDaemonSeq: 900, limit: 64 }]);
});
