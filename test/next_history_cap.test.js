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

test('only an exact primary history request returns private origin evidence and never broadcasts it', async t => {
  const frame = require('./fixtures/assistant-thread-origin-wire.json')[6];
  const primary = { stream_id: frame.stream_id, session_kind: 'assistant_composite', session_generation: frame.session_generation };
  const before = { sessions: client._sessions, events: client._events, send: client.sendCommand, forward: client._forwardFrame };
  const sent = [], forwarded = [];
  client._sessions = [primary];
  client.sendCommand = async payload => { sent.push(payload); return structuredClone(frame); };
  client._forwardFrame = value => forwarded.push(value);
  t.after(() => { client._sessions = before.sessions; client._events = before.events; client.sendCommand = before.send; client._forwardFrame = before.forward; });
  const result = await client.requestStreamEvents({ streamId: frame.stream_id, includeThreadOrigins: true });
  assert.equal(sent[0].include_thread_origins, true);
  assert.deepEqual(result.originEvents[0].raw.thread_origin, frame.events[0].raw.thread_origin);
  assert.equal(result.originEvents[0].text, undefined);
  for (const event of [...client._events, ...forwarded.flatMap(value => value.events || [])])
    assert.equal(event.raw?.thread_origin, undefined);
  assert.equal(forwarded.length, 0, 'the host must not push bare rows before the answer');
  assert.deepEqual(result.events.map(row => row.daemon_seq), frame.events.map(row => row.daemon_seq));
  assert.ok(result.events.every(row => !row.raw?.thread_origin));
  const refresh = await client.requestStreamEvents({ streamId: frame.stream_id, includeThreadOrigins: true, originsOnly: true });
  assert.deepEqual(refresh.originEvents, result.originEvents);
  assert.equal(refresh.nextBeforeDaemonSeq, result.nextBeforeDaemonSeq);
  assert.equal(forwarded.length, 0, 'an origin refresh does not send the page again');
  assert.equal(refresh.events, undefined);
  sent.pop();
  const plain = await client.requestStreamEvents({ streamId: frame.stream_id });
  assert.equal(sent[1].include_thread_origins, undefined);
  assert.equal(plain.originEvents, undefined);
  assert.equal(forwarded.length, 1, 'an ordinary history request still gets its push');
  const recovered = await client.requestStreamEvents({ streamId: frame.stream_id, generation: frame.session_generation, includeThreadOrigins: true });
  assert.equal(sent[2].include_thread_origins, undefined);
  assert.equal(recovered.originEvents, undefined);
  const foreign = await client.requestStreamEvents({ streamId: 'fixture:other', includeThreadOrigins: true });
  assert.equal(sent[3].include_thread_origins, undefined);
  assert.equal(foreign.originEvents, undefined);

  let finish;
  client.sendCommand = () => new Promise(resolve => { finish = resolve; });
  const delayed = client.requestStreamEvents({ streamId: frame.stream_id, includeThreadOrigins: true });
  client._sessions = [{ ...primary, session_generation: 'changed' }];
  finish(frame);
  assert.equal((await delayed).originEvents, undefined);
});

test('ordinary live frames and shared host event cache discard origin metadata', t => {
  const frame = require('./fixtures/assistant-thread-origin-wire.json')[6];
  const event = structuredClone(frame.events[0]);
  event.raw.thread = {id:'thr-'+'b'.repeat(32), title:'Private origin name'};
  const previous = {events: client._events, emit:client._emitFrame};
  const sent = [];
  client._events = []; client._emitFrame = payload => sent.push(payload);
  t.after(() => { client._events = previous.events; client._emitFrame = previous.emit; });
  client._push(event);
  client._forwardFrame({type:'chat.event',event});
  client._forwardFrame({type:'snapshot',events:[event]});
  for (const row of [client._events[0],sent[0].event,sent[1].events[0]]) {
    assert.equal(row.raw.thread_origin,undefined);
    assert.equal(row.raw.thread,undefined);
    assert.equal(row.message_id,event.message_id);
    assert.equal(row.text,event.text);
  }
  assert.ok(event.raw.thread_origin,'source remains available for exact authorized history proof');
});

test('an incomplete final history answer suppresses evidence from earlier chunks and keeps ordinary rows', async t => {
  const reader = new client.constructor();
  t.after(() => reader.destroy());
  const page = require('./fixtures/assistant-thread-origin-wire.json')[6];
  reader._sessions = [{ stream_id: page.stream_id, session_kind: 'assistant_composite', session_generation: page.session_generation }];
  reader.connected = true;
  reader._ws = { readyState: 1, terminate() {}, send(raw) {
    const { request_id } = JSON.parse(raw);
    reader._handleCommandResponse({ ...structuredClone(page), request_id, type: 'request_stream_events.chunk' });
    reader._handleCommandResponse({ ...page, request_id, type: 'request_stream_events.ok', events: [], thread_origins_incomplete: true });
  } };
  const pushed = [];
  const result = await reader.requestStreamEvents({ streamId: page.stream_id, includeThreadOrigins: true }, frame => pushed.push(frame));
  assert.equal(result.threadOriginsIncomplete, true);
  assert.equal(result.originEvents, undefined);
  assert.equal(result.events.length, page.events.length);
  assert.equal(pushed.length, 0);
  assert.doesNotMatch(JSON.stringify([result.events, reader._events]), /thread_origin/);
});
