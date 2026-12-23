'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createTransport } = require('../renderer/web_cc');

function harness(t) {
  let socket, fireTimeout, timeoutMs;
  const previous = global.WebSocket;
  class FakeSocket {
    static OPEN = 1;
    constructor() { socket = this; this.readyState = 0; this.handlers = {}; this.sent = []; }
    addEventListener(name, fn) { this.handlers[name] = fn; }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    close() { this.readyState = 3; this.handlers.close?.({}); }
    open() { this.readyState = 1; this.handlers.open?.({}); }
    deliver(frame) { this.handlers.message?.({ data: JSON.stringify(frame) }); }
  }
  global.WebSocket = FakeSocket;
  const transport = createTransport({ url: 'ws://fixture', logger: { warn() {} },
    setTimer: (fn, ms) => { fireTimeout = fn; timeoutMs = ms; return 1; }, clearTimer: () => {} });
  t.after(() => { transport.close(); global.WebSocket = previous; }); socket.open();
  return { transport, socket, deadline: () => timeoutMs, expire: () => fireTimeout?.() };
}

test('silent append times out once, drops a late reply and permits an independent new call', async t => {
  const { transport, socket, deadline, expire } = harness(t);
  const first = transport.call('thread-ledger:append', 'scope', { request_id: 'first' });
  const rejected = assert.rejects(first, /unresolved/); assert.equal(deadline(), 12000);
  expire(); await rejected; assert.equal(socket.sent.length, 1);
  socket.deliver({ id: socket.sent[0].id, ok: true, result: { state: 'answered' } });
  const second = transport.call('thread-ledger:append', 'scope', { request_id: 'second' });
  assert.equal(socket.sent.length, 2); assert.equal(socket.sent[1].args[1].request_id, 'second');
  socket.deliver({ id: socket.sent[1].id, ok: true, result: { state: 'admitted' } });
  assert.equal((await second).state, 'admitted'); assert.equal(socket.sent.length, 2);
});

for (const method of ['thread-ledger:timeline', 'thread-ledger:status', 'thread-scope:get']) {
  test(method + ' drops a silent read and ignores its late response on the same open socket', async t => {
    const { transport, socket, deadline, expire } = harness(t);
    const first = transport.call(method, 'scope', 'thread', 'original', 'read-one');
    first.catch(() => {}); // Let teardown reject a request even if the deadline assertion fails.
    assert.equal(deadline(), 12000);
    const failed = assert.rejects(first, { code: 'thread_read_timeout' });
    expire();
    await failed;
    const second = transport.call(method, 'scope', 'thread', 'original', 'read-two');
    socket.deliver({ id: socket.sent[0].id, ok: true, result: 'obsolete' });
    socket.deliver({ id: socket.sent[1].id, ok: true, result: 'fresh' });
    assert.equal(await second, 'fresh');
    assert.deepEqual(socket.sent.map(frame => frame.method), [method, method]);
  });
}

test('a silent timeline or status reply cannot stall the mounted panel on an open connection', async t => {
  const { JSDOM } = require('jsdom');
  const { buildCc } = require('../renderer/web_cc');
  const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
  const { createThreadOutbox } = require('../renderer/next/thread_outbox');
  const { mountThreadPanel: rawMountThreadPanel } = require('../renderer/next/thread_panel');
  const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
  function mountThreadPanel(host, options) { installSharedChatView(host.ownerDocument.defaultView); return rawMountThreadPanel(host, options); }
  const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
  const { transport, socket, expire } = harness(t);
  const browser = buildCc(transport, {});
  const dom = new JSDOM('<div id="root"></div>'), env = dom.window;
  const timers = new Map(), data = new Map(), tick = () => new Promise(resolve => setImmediate(resolve));
  let sequence = 0;
  env.setTimeout = fn => { const id = ++sequence; timers.set(id, fn); return id; };
  env.clearTimeout = id => timers.delete(id);
  const runNext = () => {
    const [id, callback] = timers.entries().next().value || [];
    assert.equal(typeof callback, 'function', 'an active timer was scheduled');
    timers.delete(id); callback();
  };
  const namespace = 'c'.repeat(64), threadId = wire.show.thread_id;
  const store = { close() {}, transact: async fn => fn({
    get: async k => structuredClone(data.get(k)), put: async (k, v) => data.set(k, structuredClone(v)),
  }) };
  const outbox = createThreadOutbox({ store, scope: namespace, clientId: 'web-profile' });
  await outbox.persistConfirmedIntent({ ...wire.append_request, request_id: 'turn' }, { confirmed: true });
  await outbox.markTransportStarted({ threadId, requestId: 'turn' });
  const scope = async () => ({ namespace, connectionGeneration: '1' });
  const empty = { type: 'thread_ledger.timeline.ok', entries: [], next_key: null };
  let opening = true;
  const panel = await mountThreadPanel(env.document.querySelector('#root'), {
    env, openStore: async () => store, boundary: createThreadShellBoundary({ readScope: scope }),
    cc: { threadScopeGet: scope, threadList: async () => wire.list, threadShow: async () => wire.show,
      threadTimeline: (...args) => opening ? empty : browser.threadTimeline(...args),
      threadStatus: (...args) => opening ? Promise.reject(new Error('unavailable')) : browser.threadStatus(...args) },

  });
  t.after(async () => { await panel.destroy(); env.close(); });
  env.document.querySelector('[aria-label="Open Existing"]').click();
  await tick(); await tick();
  opening = false;
  runNext(); await tick();
  assert.equal(socket.sent.at(-1).method, 'thread-ledger:timeline');
  // Simulate missing responses at both stages of a single refresh.
  expire();
  await tick();
  assert.equal(socket.sent.at(-1).method, 'thread-ledger:status');
  expire(); await tick();
  assert.ok(timers.size, 'a new poll must be scheduled even after both timeouts');
  runNext(); await tick();
  const entry = { ...wire.timeline.entries[1], text: 'Late phone answer', opening_words: 'Late phone answer' };
  const next_key = [entry.happened_at, entry.subject_id, entry.subject_kind, entry.subject_stream];
  const deliver = (index, result) => socket.deliver({ id: socket.sent[index].id, ok: true, result });
  deliver(0, empty);
  deliver(2, { ...empty, next_key, entries: [entry] });
  await tick();
  assert.match(env.document.querySelector('.threads-history').textContent, /Late phone answer/);
  assert.deepEqual(socket.sent.map(f => f.method), ['thread-ledger:timeline', 'thread-ledger:status',
    'thread-ledger:timeline', 'thread-ledger:status']);
  const status = i => ({ type: 'thread_ledger.thread.append.status.ok', thread_id: threadId,
    original_request_id: 'turn', request_id: socket.sent[i].args.at(-1), state: 'unknown' });
  deliver(1, status(1));
  deliver(3, status(3));
  await tick();
  assert.ok(timers.size);
  assert.equal((await outbox.readStatus(threadId, 'turn')).state, 'pending');
});
