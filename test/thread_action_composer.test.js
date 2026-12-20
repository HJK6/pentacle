'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountThreadActionComposer } = require('./fixtures/thread_action_composer');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const { createThreadActions } = require('../renderer/next/thread_actions');
const { readTimelinePage } = require('../renderer/next/threads_read_model');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
function fixtureStore() {
  const data = new Map(); let tail = Promise.resolve();
  return { transact(fn) {
    const work = tail.then(async () => {
      const next = new Map([...data].map(([key, value]) => [key, structuredClone(value)]));
      const result = await fn({ get: async key => next.get(key), put: async (key, value) => next.set(key, structuredClone(value)) });
      data.clear(); for (const [key, value] of next) data.set(key, value); return result;
    });
    tail = work.catch(() => {}); return work;
  } };
}

test('mounted fixture restores thread draft, persists exact input before explicit send and locks after uncertainty', async t => {
  const dom = new JSDOM('<div id="host"></div>'), calls = [];
  const outbox = { async readDraftSnapshot(id) { calls.push(['read', id]); return { text: 'saved', version: 1 }; },
    async saveDraft(id, text) { calls.push(['save', id, text]); return 2; } };
  const actions = { async restore() { return []; }, async send(value) { calls.push(['send', value]);
    value.onBeforePersist(); value.onCommitted(); throw new Error('interrupted'); } };
  const thread = { id: 'thread-a', title: 'A' };
  const view = await mountThreadActionComposer(dom.window.document.querySelector('#host'), { thread, outbox, actions,
    env: dom.window, isCurrent: () => true, getShow: async () => ({ fixture: true }),
    makeIntent: (id, input) => ({ thread_id: id, input }) });
  t.after(async () => { await view.dispose(); dom.window.close(); });
  const input = dom.window.document.querySelector('[data-next-message]');
  assert.equal(input.value, 'saved'); input.value = '  exact\nbody  ';
  input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  const button = [...dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Send');
  button.click(); await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls.slice(0, 2), [['read', 'thread-a'], ['save', 'thread-a', '  exact\nbody  ']]);
  assert.equal(calls[2][1].intent.input, '  exact\nbody  '); assert.equal(calls[2][1].confirmed, true);
  assert.equal(button.disabled, true); button.click(); await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.filter(call => call[0] === 'send').length, 1);
});

test('mounted fixture connects draft and explicit input through outbox to synthetic transport', async t => {
  const dom = new JSDOM('<div id="host"></div>'), store = fixtureStore(), frames = [];
  const outbox = createThreadOutbox({ store, scope: 'fixture', clientId: 'client' });
  const actions = createThreadActions({ outbox, nextId: () => 'fixture-status', isCurrent: () => true,
    transport: async (prefix, payload, options) => {
      if (prefix === 'thread_ledger.thread.append.status') return { type: 'thread_ledger.thread.append.status.ok',
        thread_id: payload.thread_id, request_id: payload.request_id, original_request_id: payload.original_request_id, state: 'unknown' };
      frames.push({ prefix, payload, options });
      assert.deepEqual(await outbox.readIntent(payload.thread_id, payload.request_id), { thread_id: payload.thread_id,
        request_id: payload.request_id, input: payload.input, expected_lead: payload.expected_lead });
      return { type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id,
        request_id: payload.request_id, state: 'admitted', dispatch_id: 'fixture-dispatch' };
    } });
  const thread = { id: wire.show.thread_id, title: wire.show.title };
  const view = await mountThreadActionComposer(dom.window.document.querySelector('#host'), { thread, outbox, actions,
    env: dom.window, isCurrent: () => true, getShow: async () => wire.show,
    makeIntent: (id, input, show) => ({ thread_id: id, request_id: 'fixture-send', input, expected_lead: show.append_target }) });
  t.after(async () => { await view.dispose(); dom.window.close(); });
  const input = dom.window.document.querySelector('[data-next-message]'); input.value = '  exact input  ';
  input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  [...dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Send').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(frames.length, 1); assert.equal(frames[0].payload.input, '  exact input  ');
  assert.equal(frames[0].options.requestId, 'fixture-send');
  assert.equal((await outbox.listIntents(thread.id))[0].dispatchId, 'fixture-dispatch');
  await view.flush(); assert.equal(await outbox.readDraft(thread.id), '');
  assert.equal(dom.window.document.querySelector('[aria-live="polite"]').textContent, 'Delivery unresolved.');
});

test('a newer same-text user edit survives first settlement and a second action has its own correlated reply', async t => {
  const dom = new JSDOM('<div id="host"></div>'), store = fixtureStore(), frames = [];
  const outbox = createThreadOutbox({ store, scope: 'fixture', clientId: 'client' });
  let settle, number = 0, statusNumber = 0;
  const actions = createThreadActions({ outbox, nextId: () => `status-${++statusNumber}`, isCurrent: () => true,
    transport: async (prefix, payload) => { frames.push(payload);
      if (prefix === 'thread_ledger.thread.append.status') { frames.pop(); return { type: 'thread_ledger.thread.append.status.ok',
        thread_id: payload.thread_id, request_id: payload.request_id, original_request_id: payload.original_request_id, state: 'unknown' }; }
      if (frames.length === 1) return await new Promise(resolve => { settle = () => resolve({
        type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id,
        request_id: payload.request_id, state: 'admitted', dispatch_id: 'dispatch-1' }); });
      return { type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id,
        request_id: payload.request_id, state: 'unknown' };
    } });
  const thread = { id: wire.show.thread_id, title: wire.show.title };
  const view = await mountThreadActionComposer(dom.window.document.querySelector('#host'), { thread, outbox, actions,
    env: dom.window, isCurrent: () => true, getShow: async () => wire.show,
    makeIntent: (id, input, show) => ({ thread_id: id, request_id: `send-${++number}`, input, expected_lead: show.append_target }) });
  t.after(async () => { await view.dispose(); dom.window.close(); });
  const input = dom.window.document.querySelector('[data-next-message]');
  const send = [...dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Send');
  input.value = 'same'; input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); send.click();
  await new Promise(resolve => setImmediate(resolve)); assert.equal(typeof settle, 'function');
  input.value = 'same'; input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  settle(); await new Promise(resolve => setImmediate(resolve)); await view.flush();
  assert.equal(input.value, 'same'); assert.equal(await outbox.readDraft(thread.id), 'same');
  assert.equal(dom.window.document.querySelector('[aria-live="polite"]').textContent, 'Delivery unresolved.');
  send.click(); await new Promise(resolve => setImmediate(resolve)); await view.flush();
  assert.deepEqual(frames.map(frame => frame.request_id), ['send-1', 'send-2']);
  assert.equal(dom.window.document.querySelector('[aria-live="polite"]').textContent, 'Delivery unresolved.');
  const reply = { ...wire.timeline.entries[0], request_id: 'send-2' };
  const page = readTimelinePage({ ...wire.timeline, entries: [reply], next_key: [reply.happened_at, reply.subject_id, reply.subject_kind, reply.subject_stream] });
  assert.equal(page.entries[0].kind, 'reply'); assert.equal(page.entries[0].requestId, frames[1].request_id);
  await view.dispose();
  const reopened = await mountThreadActionComposer(dom.window.document.querySelector('#host'), { thread, outbox, actions,
    env: dom.window, isCurrent: () => true, getShow: async () => wire.show,
    makeIntent: () => { throw new Error('remount must not create an intent'); } });
  t.after(async () => { await reopened.dispose(); });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(dom.window.document.querySelector('[aria-live="polite"]').textContent, 'Delivery unresolved.');
  assert.equal(frames.length, 2);
});
