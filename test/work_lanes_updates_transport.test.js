'use strict';
// Lane updates feed transport (D27): the hello asks for work_lane_updates_v1, the client sends the two feed requests
// only after the daemon confirmed it, and the bridge carries them for authorized Web senders only.
const test = require('node:test');
const assert = require('node:assert/strict');
const clientSingleton = require('../main/chat_stream_client');
const { createCcHandlers, createCollector } = require('../main/cc_handlers');
const { buildCc } = require('../renderer/web_cc');

const confirmed = () => {
  const client = new clientSingleton.constructor(), sent = [];
  client._capabilities = { work_lanes_v1: true, work_lane_updates_v1: true };
  client.sendCommand = async (...args) => { sent.push(args); return { type: `${args[0].type}.ok` }; };
  return { client, sent };
};

test('the hello asks for the lane updates feed beside work lanes', () => {
  const client = new clientSingleton.constructor();
  client._cfg = {};
  const { capabilities } = client._helloPayload({ type: 'welcome' }, { kind: 'v1', token: 'fixture' });
  assert.equal(capabilities.work_lanes_v1, true);
  assert.equal(capabilities.work_lane_updates_v1, true);
});

test('workLanesUpdates sends one page request with only the feed selectors', async () => {
  const { client, sent } = confirmed();
  await client.workLanesUpdates({ lane_id: 'lane_fixture', goal_id: 'g_fixture', kinds: ['item_blocked', 'major_decision'],
    limit: 5, before: 41, type: 'work_lanes.updates.seen', scope: 'all', through: 9, extra: true });
  await client.workLanesUpdates({});
  await client.workLanesUpdates();
  assert.deepEqual(sent, [
    [{ type: 'work_lanes.updates', lane_id: 'lane_fixture', goal_id: 'g_fixture', kinds: ['item_blocked', 'major_decision'], limit: 5, before: 41 },
      'work_lanes.updates', { rawResponse: true }],
    [{ type: 'work_lanes.updates' }, 'work_lanes.updates', { rawResponse: true }],
    [{ type: 'work_lanes.updates' }, 'work_lanes.updates', { rawResponse: true }],
  ]);
});

test('workLanesUpdatesSeen sends either the shown ids or the visit scope, never both', async () => {
  const { client, sent } = confirmed();
  await client.workLanesUpdatesSeen({ update_ids: ['item:a', 'item:b'], scope: 'all', through: 3 });
  await client.workLanesUpdatesSeen({ scope: 'lane_fixture', through: 0, lane_id: 'x' });
  assert.deepEqual(sent, [
    [{ type: 'work_lanes.updates.seen', update_ids: ['item:a', 'item:b'] }, 'work_lanes.updates.seen', { rawResponse: true }],
    [{ type: 'work_lanes.updates.seen', scope: 'lane_fixture', through: 0 }, 'work_lanes.updates.seen', { rawResponse: true }],
  ]);
});

test('nothing is read or marked until the daemon confirms the feed on this connection', async () => {
  for (const capabilities of [{}, { work_lanes_v1: true }, { work_lane_updates_v1: 'yes' }]) {
    const { client, sent } = confirmed();
    client._capabilities = capabilities;
    await assert.rejects(client.workLanesUpdates({ limit: 30 }), error => error.error_code === 'unsupported');
    await assert.rejects(client.workLanesUpdatesSeen({ scope: 'all', through: 4 }), error => error.error_code === 'unsupported');
    assert.equal(sent.length, 0);
  }
});

test('the bridge carries feed requests for authorized senders and returns daemon refusals as replies', async () => {
  const calls = [];
  const refusal = { type: 'work_lanes.updates.seen.error', error_code: 'work_lanes_unauthorized', error: 'only the operator can mark updates seen' };
  const page = { type: 'work_lanes.updates.ok', rows: [], next: null, head: 0, new_total: 0 };
  const client = {
    workLanesUpdates: request => { calls.push(['read', request]); return Promise.resolve(page); },
    workLanesUpdatesSeen: request => { calls.push(['mark', request]); return Promise.reject(refusal); },
  };
  let allowed = true;
  const collector = createCollector();
  createCcHandlers({ CONFIG: {}, chatStreamClient: client, authorizeLaneShow: () => allowed }).register(collector);
  const read = collector.table['chat-stream:work-lanes-updates'].handler, mark = collector.table['chat-stream:work-lanes-updates-seen'].handler;
  assert.deepEqual(await read({ sender: {} }, { limit: 30 }), page);
  assert.deepEqual(await mark({ sender: {} }, { scope: 'all', through: 0 }), refusal, 'a daemon refusal is the reply, not a bridge failure');
  allowed = false;
  await assert.rejects(read({ sender: {} }, { limit: 30 }), /unauthorized/);
  await assert.rejects(mark({ sender: {} }, { update_ids: ['item:a'] }), /unauthorized/);
  assert.deepEqual(calls, [['read', { limit: 30 }], ['mark', { scope: 'all', through: 0 }]], 'an unauthorized sender never reaches the daemon');
});

test('a transport failure stays a failure through the bridge', async () => {
  const client = { workLanesUpdates: () => Promise.reject(new Error('Not connected')), workLanesUpdatesSeen: () => Promise.reject({ error_code: 'unsupported' }) };
  const collector = createCollector();
  createCcHandlers({ CONFIG: {}, chatStreamClient: client, authorizeLaneShow: () => true }).register(collector);
  await assert.rejects(collector.table['chat-stream:work-lanes-updates'].handler({ sender: {} }, {}), /Not connected/);
  await assert.rejects(collector.table['chat-stream:work-lanes-updates-seen'].handler({ sender: {} }, {}), error => error.error_code === 'unsupported');
});

test('the Web bridge exposes the two feed calls on window.cc', async () => {
  const calls = [];
  const cc = buildCc({ call: (channel, ...args) => { calls.push([channel, ...args]); return Promise.resolve({ ok: true }); }, fire() {}, on() {} }, {});
  await cc.workLanesUpdates({ lane_id: 'lane_fixture', limit: 30 });
  await cc.workLanesUpdatesSeen({ scope: 'all', through: 7 });
  assert.deepEqual(calls, [
    ['chat-stream:work-lanes-updates', { lane_id: 'lane_fixture', limit: 30 }],
    ['chat-stream:work-lanes-updates-seen', { scope: 'all', through: 7 }],
  ]);
});
