'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const singleton = require('../main/chat_stream_client');
const { dispatchAuthorizedAppend } = require('../server/thread_append_guard');
const append = () => ({ type: 'thread_ledger.thread.append.v1', thread_id: 'thread', request_id: 'request',
  input: '  exact  ', expected_lead: { stream_id: 'lead', generation: 'gen' } });

function setup(t) {
  const client = new singleton.constructor(), sent = [];
  client.connected = true; client._ws = { readyState: 1, send: raw => sent.push(JSON.parse(raw)), terminate() {} };
  t.after(() => client.destroy()); return { client, sent };
}
test('normal queue capacity sends one pinned append synchronously', async t => {
  const { client, sent } = setup(t), sender = {};
  const pending = dispatchAuthorizedAppend({ client, payload: append(), sender,
    authorized: value => value === sender, destinationCurrent: (_, value) => value.thread_id === 'thread' });
  assert.equal(sent.length, 1); assert.deepEqual(sent[0], append());
  client._handleCommandResponse({ type: 'thread_ledger.thread.append.v1.ok', request_id: 'request', state: 'unknown' });
  assert.equal((await pending).state, 'unknown');
});
test('a queued append fails when admitted later and emits no append frame', async t => {
  const { client, sent } = setup(t);
  const holds = [];
  for (let i = 0; i < 6; i++) {
    const id = `hold-${i}`; holds.push(client.sendCommand({ type: 'fixture.hold', request_id: id }, 'fixture.hold', { requestId: id }).catch(() => {}));
  }
  assert.equal(sent.length, 6);
  const pending = dispatchAuthorizedAppend({ client, payload: append(), sender: {}, authorized: () => true, destinationCurrent: () => true });
  const rejected = assert.rejects(pending, error => error?.error === 'Thread append authority unavailable');
  assert.equal(sent.length, 6);
  client._handleCommandResponse({ type: 'fixture.hold.ok', request_id: 'hold-0' });
  await rejected; assert.equal(sent.some(frame => frame.type === 'thread_ledger.thread.append.v1'), false);
});
test('authority and captured destination are rechecked at dispatch', async () => {
  const sender = {}, payload = append();
  let allowed = true, current = true, frames = 0;
  const client = { _ws: {}, sendCommand(_payload, _prefix, options) {
    assert.equal(options.timeoutMs, 10000);
    allowed = false; assert.throws(() => options.beforeSend(), /authority/); allowed = true;
    current = false; assert.throws(() => options.beforeSend(), /authority/); current = true;
    options.beforeSend(); frames++; return Promise.resolve('ok');
  } };
  assert.equal(await dispatchAuthorizedAppend({ client, payload, sender, authorized: () => allowed,
    destinationCurrent: (_, captured) => current && captured.expected_lead.generation === 'gen' }), 'ok');
  assert.equal(frames, 1);
});

test('a linked opening forwards only a valid, immutable source reference', async () => {
  const payload = { type: 'thread_ledger.thread.start.v2', request_id: 'open', input: 'Question',
    linked_from: 'thr-' + 'a'.repeat(32) };
  const client = { _ws: {}, sendCommand(frame) { return frame; } };
  const send = value => dispatchAuthorizedAppend({ client, payload: value, sender: {},
    authorized: () => true, destinationCurrent: () => true });
  const frame = send(payload);
  assert.deepEqual(frame, payload);
  assert.ok(Object.isFrozen(frame));
  for (const linked_from of [null, 'bad', '', 1]) assert.throws(() => send({...payload, linked_from}));
  assert.throws(() => send({...payload, source_title: 'Hidden'}));
});

test('thread media survives the authorized append boundary and cannot become a text send', () => {
  const client = { _ws: {}, sendCommand(frame, prefix, options) { options.beforeSend(); return frame; } };
  const send = payload => dispatchAuthorizedAppend({ client, payload, sender: {}, authorized: () => true, destinationCurrent: () => true });
  const attachments = [{ key: 'a'.repeat(64), mime: 'image/png', width: 10, height: 12, bytes: 65 }];
  for (const target of [{ type: 'thread_ledger.thread.append.v2', thread_id: 'thr-' + 'a'.repeat(32) },
    { type: 'thread_ledger.thread.start.v2' }]) {
    for (const media of [{ attachments }, { voice: { duration_s: 4 } }]) {
      const payload = { ...target, request_id: 'record', input: 'Look at this', ...media };
      const saved = send(payload);
      assert.deepEqual(saved, payload);
      assert.ok(Object.isFrozen(saved.attachments?.[0] || saved.voice));
    }
    assert.throws(() => send({ ...target, request_id: 'record', input: 'caption', attachments: [{}] }));
  }
});
