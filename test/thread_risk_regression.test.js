'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountThreadComposer } = require('./fixtures/thread_action_composer');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { renderLedgerHistory } = require('../renderer/next/chat');
const { createThreadRpc } = require('../server/thread_rpc');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const { createThreadActions } = require('../renderer/next/thread_actions');
const { createThreadDraftQueue } = require('../renderer/next/thread_draft_queue');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const flush = () => new Promise(resolve => setImmediate(resolve));

function setup({ reconcile, retry } = {}) {
  const dom = new JSDOM('<div id="host"></div>'), calls = [];
  const thread = { id: wire.show.thread_id, title: 'Existing' }, original = { thread_id: thread.id,
    request_id: 'original', input: 'first input', expected_lead: { ...wire.show.append_target } };
  const outbox = { async readDraftSnapshot() { return { text: null, version: 0 }; } };
  const draftQueue = { async load(id, box) { return { ...(await box.readDraftSnapshot(id)), failed: false }; }, async save() { return 1; }, claim: require('../renderer/next/draft_claim').createDraftClaim };
  const saved = [{ intent: original, state: 'admitted', dispatchId: 'dispatch' }];
  const actions = { async restore() { return saved.slice(); },
    async reconcile(id, requestId) { calls.push(requestId); return reconcile ? reconcile(id, requestId) : {
      statusRequestId: 'read-1', response: { state: 'not_delivered' }, state: { state: 'not_delivered' } }; },
    async retry(value) { calls.push(['retry', value.newRequestId]); saved.push({ intent: { ...original, request_id: value.newRequestId,
      retry_of: original.request_id }, state: 'admitted', dispatchId: 'second-dispatch' });
      return retry ? retry(value) : { state: 'admitted' }; } };
  return { dom, calls, original, options: { thread, outbox, draftQueue, actions, isCurrent: () => true,
    isCurrentRead: () => true, getShow: async () => wire.show, makeIntent: (id, input, show) => ({
      thread_id: id, request_id: 'successor', input, expected_lead: show.append_target }), env: dom.window } };
}

test('ordinary refresh reconciles admitted inputs to their actual terminal status', async t => {
  const x = setup(); const view = await mountThreadComposer(x.dom.window.document.querySelector('#host'), x.options);
  t.after(async () => { await view.dispose(); x.dom.window.close(); }); await flush();
  assert.deepEqual(x.calls, ['original']);
  assert.match(x.dom.window.document.querySelector('[aria-label="Pending thread inputs"]').textContent, /Not delivered/);
});

test('ordinary refresh reports failed-after-delivery and does not offer retry', async t => {
  const x = setup({ reconcile: () => ({ statusRequestId: 'read-1', response: { state: 'failed_after_delivery' },
    state: { state: 'failed_after_delivery' } }) });
  const view = await mountThreadComposer(x.dom.window.document.querySelector('#host'), x.options);
  t.after(async () => { await view.dispose(); x.dom.window.close(); }); await flush();
  assert.deepEqual(x.calls, ['original']);
  assert.match(x.dom.window.document.querySelector('[aria-label="Pending thread inputs"]').textContent, /Failed after delivery/);
  assert.equal([...x.dom.window.document.querySelectorAll('button')].some(item => item.textContent === 'Retry' && !item.hidden), false);
});

test('unknown status never exposes retry even when an older stored state was not delivered', async t => {
  const x = setup({ reconcile: () => ({ statusRequestId: 'read-1', response: { state: 'unknown' },
    state: { state: 'not_delivered' } }) });
  const view = await mountThreadComposer(x.dom.window.document.querySelector('#host'), x.options);
  t.after(async () => { await view.dispose(); x.dom.window.close(); }); await flush();
  const row = x.dom.window.document.querySelector('[data-thread-request-id="original"]');
  assert.match(row.textContent, /Delivery unknown/);
  assert.equal([...row.querySelectorAll('button')].some(item => item.textContent === 'Retry' && !item.hidden), false);
});

for (const newer of ['different input', 'same input']) {
  test(`lost ack preserves an explicit newer ${newer === 'same input' ? 'identical' : 'edited'} draft and permits its own send`, async t => {
    const dom = new JSDOM('<div id="host"></div>'), data = new Map(), frames = [];
    let tail = Promise.resolve(), rejectFirst, sendNumber = 0, readNumber = 0;
    const store = { transact(fn) { const work = tail.then(async () => { const next = new Map([...data].map(([k,v]) => [k, structuredClone(v)]));
      const value = await fn({ get: async key => next.get(key), put: async (key, value) => next.set(key, structuredClone(value)) });
      data.clear(); for (const [key, value] of next) data.set(key, value); return value; }); tail = work.catch(() => {}); return work; } };
    const namespace = newer === 'same input' ? 'same-scope' : 'different-scope';
    const outbox = createThreadOutbox({ store, scope: namespace, clientId: 'client' });
    const queue = createThreadDraftQueue({ namespace, outbox });
    const actions = createThreadActions({ outbox, isCurrent: () => true, nextId: () => `read-${++readNumber}`,
      transport: async (prefix, payload) => {
        if (prefix.endsWith('.status')) return { type: 'thread_ledger.thread.append.status.ok', thread_id: payload.thread_id,
          request_id: payload.request_id, original_request_id: payload.original_request_id, state: 'unknown' };
        frames.push(payload); if (frames.length === 1) return await new Promise((_, reject) => { rejectFirst = reject; });
        return { type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id, request_id: payload.request_id,
          state: 'admitted', dispatch_id: 'second-dispatch' };
      } });
    const thread = { id: wire.show.thread_id, title: wire.show.title };
    const view = await mountThreadComposer(dom.window.document.querySelector('#host'), { thread, outbox, draftQueue: queue, actions,
      env: dom.window, isCurrent: () => true, getShow: async () => wire.show,
      makeIntent: (id, input, show) => ({ thread_id: id, request_id: `send-${++sendNumber}`, input, expected_lead: show.append_target }) });
    t.after(async () => { await view.dispose(); dom.window.close(); });
    const input = dom.window.document.querySelector('[data-next-message]');
    const send = [...dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Send');
    input.value = 'same input'; input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); send.click();
    await flush(); assert.equal(typeof rejectFirst, 'function');
    input.value = newer; input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); rejectFirst(new Error('lost ack'));
    await flush(); await flush(); assert.equal(input.value, newer); assert.equal(send.disabled, false);
    send.click(); await flush(); await flush();
    assert.deepEqual(frames.map(frame => frame.request_id), ['send-1', 'send-2']);
    assert.equal(frames[1].input, newer);
  });
}

test('after retry the status control addresses the new successor request', async t => {
  const x = setup({ reconcile: (_id, request) => ({ statusRequestId: 'read-1',
    response: { state: request === 'original' ? 'not_delivered' : 'admitted' },
    state: { state: request === 'original' ? 'not_delivered' : 'admitted' } }) });
  const view = await mountThreadComposer(x.dom.window.document.querySelector('#host'), x.options);
  t.after(async () => { await view.dispose(); x.dom.window.close(); });
  const button = label => [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === label);
  await flush(); button('Retry').click(); await flush(); await flush();
  const successor = x.dom.window.document.querySelector('[data-thread-request-id="successor"]'); assert.ok(successor);
  successor.querySelector('button').click(); await flush();
  assert.equal(x.calls.some(value => Array.isArray(value) && value[1] === 'successor'), true);
  assert.equal(x.calls.at(-1), 'successor');
});

test('an immediately answered retry refreshes the successor reply', async t => {
  const replies = [];
  const x = setup({ retry: () => ({ state: 'answered' }) }); x.options.onReply = id => replies.push(id);
  const view = await mountThreadComposer(x.dom.window.document.querySelector('#host'), x.options);
  t.after(async () => { await view.dispose(); x.dom.window.close(); }); await flush();
  [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Retry').click();
  await flush(); await flush(); assert.deepEqual(replies, ['successor']);
});

test('two replies retain request IDs without visible quotations even in reverse order', () => {
  const dom = new JSDOM('<div id="host"></div>'), host = dom.window.document.querySelector('#host');
  const item = (identity, kind, text, requestId) => ({ identity: [identity], kind, text, requestId,
    happenedAt: '2026-01-01T00:00:00Z', author: 'fixture', pointer: {}, preview: false, sourceMissing: false });
  const entries = [item('r2','reply','answer two','req-2'), item('r1','reply','answer one','req-1'),
    item('i1','input','first input','req-1'), item('i2','input','second input','req-2')];
  installSharedChatView(dom.window);
  renderLedgerHistory(host, entries);
  const rows = [...host.querySelectorAll('[data-transcript-key]')];
  const first = rows.find(row => row.querySelector('.slot-chat-line')?.textContent.trim() === 'answer one'), second = rows.find(row => row.querySelector('.slot-chat-line')?.textContent.trim() === 'answer two');
  assert.equal(first.dataset.threadRequestId, 'req-1');
  assert.equal(second.dataset.threadRequestId, 'req-2');
  assert.doesNotMatch(host.textContent, /Reply to:|fixture/);
  renderLedgerHistory(host, [entries[0]]);
  assert.equal(host.querySelector('.thread-reply-context'), null);
  renderLedgerHistory(host, [entries[0], entries[3], item('duplicate','input','different input','req-2')]);
  assert.equal(host.querySelector('.thread-reply-context'), null);
  dom.window.close();
});

test('only the exact correlated daemon stale-lead refusal is returned without raw error text', async () => {
  const sender = {}, scope = 'a'.repeat(64), payload = wire.append_request;
  let refusal = { type: 'thread_ledger.thread.append.v1.error', request_id: payload.request_id,
    error_code: 'thread_public_append_stale_lead', error: 'private detail' };
  const client = { _ws: {}, sendCommand(frame, _prefix, options) { options.beforeSend();
    return frame.type === 'thread_ledger.thread.show' ? Promise.resolve(wire.show) : Promise.reject(refusal); } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: (candidate, value) => candidate === sender && value === scope } });
  await rpc.show({ sender }, scope, payload.thread_id);
  assert.deepEqual(await rpc.append({ sender }, scope, payload), { type: refusal.type, request_id: payload.request_id, error_code: refusal.error_code });
  for (const invalid of [ { code: 'thread_public_append_stale_lead' }, { ...refusal, request_id: 'other' },
    { ...refusal, type: 'other.error' }, { error: 'lost ack' } ]) {
    refusal = invalid; await assert.rejects(rpc.append({ sender }, scope, payload));
  }
});
