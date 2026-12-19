'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createNewChatForm } = require('../renderer/next/new_chat');

test('explicit global tuple remains explicit and ambiguous retry keeps identity', async () => {
  const requests = [];
  const catalog = { catalog_version: 'v', profiles: { desktop_manual: { claude: ['global', 'high'] } },
    models: { claude: { global: { efforts: ['high'] }, host: { efforts: ['high'] } } },
    spawn_defaults: { providers: { claude: { model: 'global', effort: 'high' } }, host_overrides: { a: { claude: { model: 'host' } } } } };
  const form = createNewChatForm({ catalog, machines: ['a','b'], spawn: async req => { requests.push(req); throw Error('lost reply'); } });
  form.select('provider','claude'); form.select('model','global');
  await form.start(); await form.start();
  assert.equal(requests[0].resolutionSource, 'explicit_override');
  assert.ok(requests[0].idempotencyKey);
  assert.equal(requests[0].idempotencyKey, requests[1].idempotencyKey);
});

test('host projection handles inherited choice, explicit pinned choice and unaffected host', () => {
  const { buildSpawnRequest } = require('../pentacle-chat-core/src/services/spawnIntent.cjs');
  const catalog = { catalog_version: 'v', profiles: { desktop_manual: { claude: ['global', 'high'] } },
    host_profiles: { a: { desktop_manual: { claude: ['override', 'medium'] } } } };
  const request = args => buildSpawnRequest({ catalog, provider: 'claude', ...args });
  assert.deepEqual([request({host:'a'}).model, request({host:'a'}).effort], ['override','medium']);
  assert.deepEqual([request({host:'b'}).model, request({host:'b'}).effort], ['global','high']);
  assert.equal(request({host:'a',model:'global',effort:'high',explicit:true}).resolutionSource,'explicit_override');
});

test('an ambiguous attempt cannot silently turn a changed selection into a new start', async () => {
  const { createSpawnIntentKeeper } = require('../pentacle-chat-core/src/services/spawnIntent.cjs');
  let count = 0;
  const keeper = createSpawnIntentKeeper(() => `key-${++count}`);
  const first = keeper.claim({host:'a', model:'m'});
  keeper.settle('ambiguous');
  assert.throws(() => keeper.claim({host:'b', model:'m'}), /previous uncertain start/);
  assert.equal(keeper.claim({host:'a', model:'m'}), first);
  keeper.settle('succeeded');
  assert.notEqual(keeper.claim({host:'a', model:'m'}), first);
});

test('desktop retry carries the same key through the real transport after socket loss', async () => {
  const transport = require('../main/chat_stream_client');
  const wires = [];
  const catalog = { catalog_version:'v', profiles:{desktop_manual:{claude:['m','high']}}, models:{claude:{m:{efforts:['high']}}} };
  function newForm() {
    const form = createNewChatForm({catalog, machines:['a','b'], spawn: request => {
      const client = new transport.constructor();
      client.connected = true;
      client._ws = {readyState:1, send: frame => {wires.push(JSON.parse(frame)); queueMicrotask(() => client._rejectPending('lost reply'));}};
      return client.spawnSession({...request, host:request.hostId});
    }});
    form.select('provider','claude'); form.select('model','m');
    return form;
  }
  const form = newForm();
  await form.start(); await form.start();
  assert.equal(wires.length, 2);
  assert.equal(wires[0].idempotency_key, wires[1].idempotency_key);
  form.select('host','b'); await form.start();
  assert.equal(wires.length, 2);
  const fresh = newForm(); await fresh.start();
  assert.notEqual(wires[0].idempotency_key, wires[2].idempotency_key);
});

test('a definitive refusal ends the attempt and a deliberate retry gets a fresh key', async () => {
  const requests = [];
  const catalog = { catalog_version:'v', profiles:{desktop_manual:{claude:['m','high']}}, models:{claude:{m:{efforts:['high']}}} };
  const form = createNewChatForm({ catalog, machines:['a'], spawn: async req => {requests.push(req); return {ok:false,code:'spawn_refused'};} });
  form.select('provider','claude'); form.select('model','m');
  await form.start(); await form.start();
  assert.notEqual(requests[0].idempotencyKey, requests[1].idempotencyKey);
});

test('machine changes refresh inherited effort but keep an explicit effort', () => {
  const catalog = { catalog_version: 'v', profiles: { desktop_manual: { claude: ['m', 'high'] } },
    host_profiles: { a: { desktop_manual: { claude: ['m', 'medium'] } } },
    models: { claude: { m: { efforts: ['medium', 'high'] } } } };
  const form = createNewChatForm({ catalog, machines: ['a', 'b'] });
  form.select('provider', 'claude');
  form.select('model', 'm');
  assert.equal(form.getState().effort, 'medium');
  form.select('host', 'b');
  assert.equal(form.getState().effort, 'high');
  form.select('effort', 'medium');
  form.select('host', 'a');
  form.select('host', 'b');
  assert.equal(form.getState().effort, 'medium');
});

test('a confirmed private draft keeps its original key and selection across reload', () => {
  const { buildDirectStart } = require('../pentacle-chat-core/src/services/spawnIntent.cjs');
  const draft = { requestId: 'start-one', confirmed: true, host: 'localhost', provider: 'claude',
    input: 'Private input marker 7g0q' };
  assert.equal(buildDirectStart({ ...draft, confirmed: false }), null);
  assert.throws(() => buildDirectStart({ ...draft, requestId: '' }));
  const started = buildDirectStart(draft);
  assert.deepEqual(started, require('../pentacle-chat-core/tests/direct-start.json'));
  assert.deepEqual(buildDirectStart(JSON.parse(JSON.stringify(draft))), started);
  assert.equal(buildDirectStart({ ...draft, effort: 'high' }).effort, 'high');
});

test('a missing starting session and unrecognized transport error preserve the original key', async () => {
  const requests = [];
  const starting = {stream_id: 'a:one', state: 'starting'};
  const replies = [{ok:true, stream_id:starting.stream_id, session:starting},
    {ok:false, code:'connection_reset'}, {ok:false, code:'spawn_refused'}, {ok:false, code:'spawn_refused'}];
  const catalog = {catalog_version:'v', profiles:{desktop_manual:{claude:['m','high']}}, models:{claude:{m:{efforts:['high']}}}};
  const form = createNewChatForm({catalog, machines:['a'], spawn: async req => { requests.push(req); return replies.shift(); }});
  form.select('provider','claude');
  form.select('model','m');
  await form.start();
  form.updateSessions([starting]);
  form.updateSessions([]);
  await form.start();
  await form.start();
  await form.start();
  const keys = requests.map(r => r.idempotencyKey);
  assert.equal(keys.length, 4);
  assert.equal(keys[1], keys[0]);
  assert.equal(keys[2], keys[0]);
  assert.notEqual(keys[3], keys[0]);
});
