'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const { createThreadDraftQueue } = require('../renderer/next/thread_draft_queue');
const { createThreadActions } = require('../renderer/next/thread_actions');
const { mountThreadComposer } = require('./fixtures/thread_action_composer');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const flush = () => new Promise(resolve => setImmediate(resolve));
function storeFixture() {
  const data = new Map(); let tail = Promise.resolve();
  return { data, transact(fn) { const work = tail.then(async () => { const next = new Map([...data].map(([k, v]) => [k, structuredClone(v)]));
    const result = await fn({ get: async key => next.get(key), put: async (key, value) => next.set(key, structuredClone(value)) });
    data.clear(); for (const [key, value] of next) data.set(key, value); return result; }); tail = work.catch(() => {}); return work; } };
}
const original = () => ({ thread_id: wire.show.thread_id, request_id: 'original', input: 'saved original', expected_lead: wire.show.append_target });

async function fixture(namespace, store = storeFixture()) {
  const dom = new JSDOM('<div id="host"></div>'), frames = [];
  const box = createThreadOutbox({ store, scope: namespace, clientId: 'client' });
  const draftQueue = createThreadDraftQueue({ namespace, outbox: box });
  const actions = createThreadActions({ outbox: box, isCurrent: () => true, nextId: () => 'status',
    transport: async (prefix, payload) => { frames.push({ prefix, payload });
      if (prefix.endsWith('.status')) return { type: 'thread_ledger.thread.append.status.ok', thread_id: payload.thread_id,
        request_id: payload.request_id, original_request_id: payload.original_request_id, state: 'unknown' };
      return { type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id, request_id: payload.request_id,
        state: 'admitted', dispatch_id: 'dispatch' }; } });
  const mount = () => mountThreadComposer(dom.window.document.querySelector('#host'), {
    thread: { id: wire.show.thread_id, title: 'Existing' }, outbox: box, draftQueue, actions, env: dom.window,
    isCurrent: () => true, getShow: async () => wire.show, makeIntent: (id, input, show) => ({ thread_id: id,
      request_id: 'new', input, expected_lead: show.append_target }) });
  return { dom, store, box, frames, mount };
}

test('Resume restores an unstarted intent for editing with zero transport; explicit unchanged Send uses its original ID', async t => {
  const x = await fixture('resume-original'); const intent = original();
  const version = await x.box.saveDraft(intent.thread_id, intent.input);
  await x.box.persistConfirmedIntent(intent, { confirmed: true, draftVersion: version });
  const view = await x.mount(); t.after(async () => { await view.dispose(); x.dom.window.close(); });
  const buttons = () => [...x.dom.window.document.querySelectorAll('button')];
  const card = x.dom.window.document.querySelector('.thread-recovery-card');
  assert.equal(card.querySelector('.thread-recovery-copy b').textContent, 'Unsent draft');
  assert.match(card.querySelector('.thread-recovery-copy').textContent, /Saved on this device/);
  buttons().find(item => item.textContent === 'Resume').click(); await flush(); await flush();
  assert.equal(x.frames.length, 0); assert.equal(x.dom.window.document.querySelector('[data-next-message]').value, intent.input);
  assert.equal(card.querySelector('.thread-recovery-copy b').textContent, 'Draft restored');
  buttons().find(item => item.textContent === 'Send').click(); await flush(); await flush(); await flush();
  const appends = x.frames.filter(frame => frame.prefix.endsWith('.v1'));
  assert.equal(appends.length, 1); assert.equal(appends[0].payload.request_id, intent.request_id);
  assert.equal(appends[0].payload.input, intent.input);
});

test('Resume never overwrites a newer draft or dispatches it', async t => {
  const x = await fixture('resume-newer'), intent = original();
  const version = await x.box.saveDraft(intent.thread_id, intent.input);
  await x.box.persistConfirmedIntent(intent, { confirmed: true, draftVersion: version });
  await x.box.saveDraft(intent.thread_id, 'newer draft');
  const view = await x.mount(); t.after(async () => { await view.dispose(); x.dom.window.close(); });
  [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Resume').click(); await flush();
  assert.equal(x.dom.window.document.querySelector('[data-next-message]').value, 'newer draft');
  assert.equal(await x.box.readDraft(intent.thread_id), 'newer draft'); assert.equal(x.frames.length, 0);
});

test('unedited Resume remains the same unstarted intent across close and reopen', async t => {
  const x = await fixture('resume-reopen'), intent = original();
  const version = await x.box.saveDraft(intent.thread_id, intent.input);
  await x.box.persistConfirmedIntent(intent, { confirmed: true, draftVersion: version });
  const first = await x.mount();
  [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Resume').click(); await flush();
  assert.equal(x.frames.length, 0); assert.equal(await x.box.readDraft(intent.thread_id), '');
  await first.dispose();
  const second = await x.mount(); t.after(async () => { await second.dispose(); x.dom.window.close(); });
  assert.equal(x.dom.window.document.querySelector('[data-next-message]').value, '');
  const resume = [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Resume');
  assert.ok(resume); resume.click(); await flush();
  assert.equal(x.frames.length, 0); assert.equal(x.dom.window.document.querySelector('[data-next-message]').value, intent.input);
  [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Send').click(); await flush(); await flush();
  assert.equal(x.frames.filter(frame => frame.prefix.endsWith('.v1'))[0].payload.request_id, intent.request_id);
});

test('legacy intent without a started marker is ambiguous and never resumable', async () => {
  const x = await fixture('resume-legacy'), intent = original();
  await x.box.persistConfirmedIntent(intent, { confirmed: true });
  for (const value of x.store.data.values()) if (value?.intent?.request_id === intent.request_id) delete value.dispatch_started;
  assert.equal((await x.box.listIntents(intent.thread_id))[0].started, true);
  assert.equal(await x.box.readUnstarted(intent.thread_id, intent.request_id), null); assert.equal(x.frames.length, 0);
  x.dom.window.close();
});

async function interruptedRetry(t, suffix) {
  const scope = 'retry-' + suffix;
  const x = await fixture(scope), intent = original(), threadId = intent.thread_id;
  const second = createThreadOutbox({ store: x.store, scope, clientId: 'client' });
  const read = statusRequestId => ({ threadId, originalRequestId: intent.request_id, statusRequestId });
  const result = (statusRequestId, state = 'not_delivered', dispatch = 'dispatch-a') => ({
    ...read(statusRequestId), response: { type: 'thread_ledger.thread.append.status.ok', thread_id: threadId,
      original_request_id: intent.request_id, request_id: statusRequestId, state,
      ...(state === 'unknown' ? {} : { dispatch_id: dispatch }) },
  });
  await x.box.persistConfirmedIntent(intent, { confirmed: true });
  await x.box.markTransportStarted({ threadId, requestId: intent.request_id });
  await x.box.reserveStatusRead(read('read-a'));
  await second.reserveStatusRead(read('read-b'));
  await x.box.recordStatus(result('read-a'));
  await x.box.persistConfirmedRetry({ ...result('read-a'), confirmed: true, newRequestId: 'successor' });
  // Close the first tab before transport starts. A second tab still has a read in flight.
  x.box.invalidate();
  const reopened = await fixture(scope, x.store);
  t.after(() => { x.dom.window.close(); reopened.dom.window.close(); });
  return { ...reopened, second, result, threadId, intent };
}

test('matching late status from another tab preserves the one interrupted retry through Resume and Send', async t => {
  const x = await interruptedRetry(t, 'same');
  await x.second.recordStatus(x.result('read-b'));
  const view = await x.mount();
  t.after(() => view.dispose());
  const button = name => [...x.dom.window.document.querySelectorAll('button')].find(b => b.textContent === name);
  button('Resume').click(); await flush();
  assert.equal(x.frames.length, 0);
  assert.equal(x.dom.window.document.querySelector('[data-next-message]').value, x.intent.input);
  button('Send').click(); await flush(); await flush();
  const sends = x.frames.filter(frame => frame.prefix.endsWith('.v1'));
  assert.equal(sends.length, 1);
  assert.equal(sends[0].payload.request_id, 'successor');
  assert.equal(sends[0].payload.retry_of, x.intent.request_id);
  assert.deepEqual(sends[0].payload.expected_lead, x.intent.expected_lead);
  assert.equal(sends[0].payload.input, x.intent.input);
  await assert.rejects(x.second.markTransportStarted({ threadId: x.threadId, requestId: 'successor' }));
});

for (const [state, dispatch] of [['unknown'], ['not_delivered', 'other'], ['answered'], ['delivered']]) {
  test('late ' + state + ' without matching evidence cannot start a retry', async t => {
    const x = await interruptedRetry(t, state);
    const late = x.second.recordStatus(x.result('read-b', state, dispatch));
    if (state === 'unknown') await late;
    else await assert.rejects(late, /conflicting/);
    await assert.rejects(x.box.markTransportStarted({ threadId: x.threadId, requestId: 'successor' }), /evidence/);
    assert.ok(await x.box.readUnstarted(x.threadId, 'successor'));
  });
}
