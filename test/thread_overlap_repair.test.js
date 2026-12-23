'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountThreadPanel: rawMountThreadPanel } = require('../renderer/next/thread_panel');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
function mountThreadPanel(host, options) { installSharedChatView(host.ownerDocument.defaultView); return rawMountThreadPanel(host, options); }
const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const flush = () => new Promise(resolve => setImmediate(resolve));
async function ticks(n = 5) { for (let i = 0; i < n; i++) await flush(); }

function makeStore(afterCommit = () => {}) {
  const data = new Map(); let tail = Promise.resolve();
  return { transact(fn) { const work = tail.then(async () => {
    const next = new Map([...data].map(([key, value]) => [key, structuredClone(value)]));
    const result = await fn({ get: async key => next.get(key), put: async (key, value) => next.set(key, structuredClone(value)) });
    data.clear(); for (const [key, value] of next) data.set(key, value); afterCommit(next); return result;
  }); tail = work.catch(() => {}); return work; }, close() {} };
}
async function setup(t, { namespace, store = makeStore(), scopeGet, show, append } = {}) {
  const dom = new JSDOM('<div id="host"></div>'), sent = [], scope = namespace.repeat(64);
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace: scope, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return scopeGet ? scopeGet(scope) : { namespace: scope, connectionGeneration: '1' }; },
    async threadList() { return wire.list; }, async threadShow(_scope, id) { return show ? show(id) : wire.show; },
    async threadTimeline() { return { type: 'thread_ledger.timeline.ok', entries: [], next_key: null }; },
    async threadStatus(_scope, id, original, request) { return { type: 'thread_ledger.thread.append.status.ok',
      thread_id: id, original_request_id: original, request_id: request, state: 'unknown' }; },
    async threadAppend(_scope, payload) { sent.push(payload); return append ? append(payload) : {
      type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id, request_id: payload.request_id,
      state: 'admitted', dispatch_id: `dispatch-${payload.request_id}` }; } };
  const panel = await mountThreadPanel(dom.window.document.querySelector('#host'), { cc, boundary, env: dom.window,
    openStore: async () => store });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await ticks();
  return { dom, sent, scope, store, boundary, panel };
}
function editor(x) { return x.dom.window.document.querySelector('[data-next-message]'); }
function sendButton(x) { return [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Send'); }
function type(x, text) { const input = editor(x); assert.ok(input); input.value = text; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true })); }

test('layout maximize and restore cannot adopt a changed lead without explicit reselection', async t => {
  let count = 0; const leadB = { ...wire.show, append_target: { stream_id: 'lead-b', generation: 'generation-b' },
    lead: { stream_id: 'lead-b', generation: 'generation-b' } };
  const x = await setup(t, { namespace: '1', show: () => ++count === 1 ? wire.show : leadB });
  type(x, 'original draft'); sendButton(x).click(); await ticks(); assert.equal(x.sent.length, 0);
  x.dom.window.document.querySelector('[aria-label="Maximize thread"]').click(); await ticks();
  x.dom.window.document.querySelector('[aria-label="Restore thread"]').click(); await ticks();
  assert.equal(editor(x).value, 'original draft'); sendButton(x).click(); await ticks();
  assert.equal(x.sent.length, 0, 'layout alone cannot retarget');
  x.dom.window.document.querySelector('.threads-back').click();
  x.dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await ticks();
  sendButton(x).click(); await ticks(); assert.equal(x.sent.length, 1); assert.equal(x.sent[0].expected_lead.stream_id, 'lead-b');
});

test('a delayed start marker serializes preparation through both append handoffs', async t => {
  let markerCommitted = false, delayed = false, release, entered;
  const gate = new Promise(resolve => { entered = resolve; });
  const store = makeStore(next => { if ([...next.values()].some(value => value?.dispatch_started === true)) markerCommitted = true; });
  const x = await setup(t, { namespace: '2', store, scopeGet(scope) {
    if (markerCommitted && !delayed) { delayed = true; entered(); return new Promise(resolve => { release = () => resolve({ namespace: scope, connectionGeneration: '1' }); }); }
    return { namespace: scope, connectionGeneration: '1' };
  } });
  type(x, 'first'); sendButton(x).click(); await gate;
  type(x, 'second'); assert.equal(sendButton(x).disabled, false); sendButton(x).click(); await ticks();
  assert.equal(x.sent.length, 0, 'second handoff waits for the first marker');
  release(); await ticks(12);
  assert.deepEqual(x.sent.map(frame => frame.input), ['first', 'second']);
});

test('a late exact stale-lead receipt remains bound to its original request after a later show', async t => {
  let releaseFirst;
  const x = await setup(t, { namespace: '3', append: payload => payload.input === 'first'
    ? new Promise(resolve => { releaseFirst = () => resolve({ type: 'thread_ledger.thread.append.v1.error',
      request_id: payload.request_id, error_code: 'thread_public_append_stale_lead' }); })
    : Promise.resolve({ type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id,
      request_id: payload.request_id, state: 'admitted', dispatch_id: 'second-dispatch' }) });
  type(x, 'first'); sendButton(x).click(); await ticks(); assert.equal(x.sent.length, 1);
  type(x, 'second'); sendButton(x).click(); await ticks(); assert.equal(x.sent.length, 2);
  releaseFirst(); await ticks(12);
  const box = createThreadOutbox({ store: x.store, scope: x.scope, clientId: 'web-profile' });
  assert.equal((await box.readStatus(wire.show.thread_id, x.sent[0].request_id)).state, 'refused_stale_lead');
  assert.equal(x.sent.length, 2);
});

test('a layout remount retains a correlated receipt for the same selection', async t => {
  let release;
  const x = await setup(t, { namespace: '4', append: payload => new Promise(resolve => {
    release = () => resolve({ type: 'thread_ledger.thread.append.v1.error', request_id: payload.request_id,
      error_code: 'thread_public_append_stale_lead' });
  }) });
  type(x, 'first'); sendButton(x).click(); await ticks(); assert.equal(x.sent.length, 1);
  x.dom.window.document.querySelector('[aria-label="Maximize thread"]').click(); await ticks();
  release(); await ticks(12);
  const box = createThreadOutbox({ store: x.store, scope: x.scope, clientId: 'web-profile' });
  assert.equal((await box.readStatus(wire.show.thread_id, x.sent[0].request_id)).state, 'refused_stale_lead');
  assert.equal(x.sent.length, 1);
});

test('a receipt after leaving the original selection cannot change its pending state', async t => {
  let release;
  const x = await setup(t, { namespace: '5', append: payload => new Promise(resolve => {
    release = () => resolve({ type: 'thread_ledger.thread.append.v1.error', request_id: payload.request_id,
      error_code: 'thread_public_append_stale_lead' });
  }) });
  type(x, 'first'); sendButton(x).click(); await ticks(); assert.equal(x.sent.length, 1);
  x.dom.window.document.querySelector('.threads-back').click(); await ticks();
  release(); await ticks(12);
  const box = createThreadOutbox({ store: x.store, scope: x.scope, clientId: 'web-profile' });
  assert.equal((await box.readStatus(wire.show.thread_id, x.sent[0].request_id)).state, 'pending');
  assert.equal(x.sent.length, 1);
});
