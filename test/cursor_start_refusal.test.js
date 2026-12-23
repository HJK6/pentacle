'use strict';

// A Cursor start refusal crosses every real adapter between the daemon socket
// and the New chat form: the production ChatStreamClient (only its websocket is
// replaced), the shared main handler, a JSON web-bridge hop and buildCc.
const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const Module = require('node:module');
const { createCcHandlers, createCollector } = require('../main/cc_handlers');
const { buildCc } = require('../renderer/web_cc');
const { createNewChatForm, modelDisplayName } = require('../renderer/next/new_chat');
const { classifySpawnFailure } = require('../pentacle-chat-core/src/services/spawnIntent.cjs');

const SIGNED_OUT = 'Cursor is signed out on this machine. Sign in with the Cursor command line, then start again.';

function loadClient() {
  class FakeWebSocket extends EventEmitter {
    constructor(url) { super(); this.url = url; this.readyState = 1; this.sent = []; FakeWebSocket.instances.push(this); }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    ping() {}
    terminate() {}
  }
  FakeWebSocket.instances = [];
  Object.assign(FakeWebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
  const clientPath = require.resolve('../main/chat_stream_client');
  const originalLoad = Module._load;
  delete require.cache[clientPath];
  Module._load = function load(request, parent, isMain) {
    return request === 'ws' ? FakeWebSocket : originalLoad.call(this, request, parent, isMain);
  };
  try {
    const client = require('../main/chat_stream_client');
    client._readToken = () => '';
    client.init({ chatStream: { heartbeatMs: 30000 } }, () => {});
    const socket = FakeWebSocket.instances[0];
    socket.emit('open');
    socket.emit('message', JSON.stringify({ type: 'welcome' }));
    socket.emit('message', JSON.stringify({ type: 'snapshot', events: [], sessions: [] }));
    return { client, socket };
  } finally {
    Module._load = originalLoad;
  }
}

function journey(reply) {
  const { client, socket } = loadClient();
  const collector = createCollector();
  createCcHandlers({ CONFIG: {}, chatStreamClient: client, harness: true }).register(collector);
  const transport = {
    // The web bridge carries the handler result as JSON.
    async call(method, ...args) {
      const result = await collector.table[method].handler({ sender: { id: 1 } }, ...args);
      return JSON.parse(JSON.stringify(result));
    },
    fire() {}, on() {},
  };
  const cc = buildCc(transport, { clipboard: { writeText() {}, readText: () => '' }, chatPopoutContext: null, reload() {} });
  const sent = [];
  const spawn = async (request) => {
    const pending = cc.chatSpawnV2(request);
    await new Promise(resolve => setImmediate(resolve));
    const frame = socket.sent.filter(item => item.type === 'spawn').at(-1);
    sent.push(frame);
    socket.emit('message', JSON.stringify({ request_id: frame.request_id, ...reply(frame) }));
    return pending;
  };
  const catalog = {
    catalog_version: 'v', profiles: { desktop_manual: { cursor: ['auto', 'default'], claude: ['claude-opus-5-5', 'high'] } },
    available_models: { cursor: { auto: { efforts: ['default'] }, 'cursor-extra': { efforts: ['default'] } },
      claude: { 'claude-opus-5-5': { efforts: ['high'] }, 'claude-sonnet-5-5': { efforts: ['high'] } } },
  };
  const form = createNewChatForm({ catalog, machines: ['local'], spawn });
  return { form, sent, client };
}

test('a Cursor refusal shows its sentence and a changed retry goes out under a fresh key', async () => {
  const { form, sent, client } = journey(() => ({ type: 'spawn.error', error_code: 'cursor_not_authenticated', error: SIGNED_OUT }));
  try {
    form.select('provider', 'cursor');
    form.select('model', 'auto');
    await form.start();
    assert.equal(form.getState().phase, 'form');
    assert.equal(form.getState().error, SIGNED_OUT);
    form.select('model', 'cursor-extra');
    await form.start();
    assert.equal(sent.length, 2, 'the changed selection was sent, not blocked');
    assert.equal(sent[1].model, 'cursor-extra');
    assert.notEqual(sent[1].idempotency_key, sent[0].idempotency_key);
    assert.equal(form.getState().error, SIGNED_OUT);
  } finally { client.destroy(); }
});

test('control: an uncertain outcome keeps its key and blocks a changed selection', async () => {
  const { form, sent, client } = journey(() => ({ type: 'spawn.error', error_code: 'internal_error', error: 'lost' }));
  try {
    form.select('provider', 'cursor');
    form.select('model', 'auto');
    await form.start();
    form.select('model', 'cursor-extra');
    await form.start();
    assert.equal(sent.length, 1);
    assert.match(form.getState().error, /Resolve the previous uncertain start/);
    form.select('model', 'auto');
    await form.start();
    assert.equal(sent.length, 2);
    assert.equal(sent[1].idempotency_key, sent[0].idempotency_key);
  } finally { client.destroy(); }
});

test('a committed Cursor refusal keeps its key through the Web adapter', async () => {
  const { form, sent, client } = journey(() => ({ type: 'spawn.error', error_code: 'cursor_not_authenticated',
    error: SIGNED_OUT, action_committed: true }));
  try {
    form.select('provider', 'cursor');
    form.select('model', 'auto');
    await form.start();
    form.select('model', 'cursor-extra');
    await form.start();
    assert.equal(sent.length, 1, 'a changed selection waits for the committed start');
    assert.match(form.getState().error, /Resolve the previous uncertain start/);
    form.select('model', 'auto');
    await form.start();
    assert.equal(sent.length, 2);
    assert.equal(sent[1].idempotency_key, sent[0].idempotency_key);
  } finally { client.destroy(); }
});

for (const [label, reply, keeps] of [
  ['a Claude refusal releases its key', { error_code: 'spawn_model_unsupported', error: 'no such model' }, false],
  ['a Claude refusal marked not committed releases its key',
    { error_code: 'spawn_model_unsupported', error: 'no such model', action_committed: false }, false],
  ['a Claude uncertain outcome keeps its key', { error_code: 'internal_error', error: 'lost' }, true],
]) {
  test(`control: ${label}`, async () => {
    const { form, sent, client } = journey(() => ({ type: 'spawn.error', ...reply }));
    try {
      form.select('provider', 'claude');
      form.select('model', 'claude-opus-5-5');
      await form.start();
      form.select('model', 'claude-sonnet-5-5');
      await form.start();
      if (keeps) {
        assert.equal(sent.length, 1);
      } else {
        assert.equal(sent.length, 2);
        assert.notEqual(sent[1].idempotency_key, sent[0].idempotency_key);
      }
    } finally { client.destroy(); }
  });
}

test('every Cursor admission code and a missing executable are definite refusals', () => {
  for (const code of ['cursor_not_authenticated', 'provider_executable_missing', 'cursor_version_mismatch',
    'cursor_status_unreadable', 'cursor_chat_create_failed', 'cursor_cwd_invalid', 'cursor_remote_unsupported',
    'cursor_named_accounts_unsupported']) {
    assert.equal(classifySpawnFailure({ code }), 'rejected', code);
    assert.equal(classifySpawnFailure({ error_code: code }), 'rejected', code);
  }
  assert.equal(classifySpawnFailure({ code: 'internal_error' }), 'ambiguous');
  assert.equal(classifySpawnFailure({ code: 'cursor_not_authenticated', action_committed: true }), 'ambiguous');
});

test('the model chip names Cursor Auto and shows any other id raw', () => {
  assert.equal(modelDisplayName('cursor', 'auto'), 'Cursor Auto');
  assert.equal(modelDisplayName('cursor', 'cursor-extra'), 'cursor-extra');
  assert.equal(modelDisplayName('claude', 'auto'), 'auto');
});

test('the New thread form does not offer Cursor; New chat does', () => {
  const catalog = {
    catalog_version: 'v', profiles: { desktop_manual: { cursor: ['auto', 'default'], claude: ['claude-opus-5-5', 'high'] } },
    available_models: { cursor: { auto: { efforts: ['default'] } }, claude: { 'claude-opus-5-5': { efforts: ['high'] } } },
  };
  const ids = options => createNewChatForm({ catalog, machines: ['local'], ...options }).getChoices().providers.map(p => p.id);
  assert.deepEqual(ids({ thread: { picker: async () => ({}) } }), ['claude']);
  assert.deepEqual(ids({}), ['cursor', 'claude']);
});
