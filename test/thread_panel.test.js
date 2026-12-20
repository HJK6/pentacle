'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountThreadPanel } = require('../renderer/next/thread_panel');
const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

function storeFixture(beforeCommit = async () => {}) {
  const data = new Map(); let tail = Promise.resolve();
  return { transact(fn) { const work = tail.then(async () => { const next = new Map([...data].map(([k, v]) => [k, structuredClone(v)]));
    const value = await fn({ get: async key => next.get(key), put: async (key, item) => next.set(key, structuredClone(item)) });
    await beforeCommit(next, data);
    data.clear(); for (const [key, item] of next) data.set(key, item); return value; }); tail = work.catch(() => {}); return work; }, close() {} };
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test('thread face opens an existing selected thread and sends only its explicit exact input through a scoped fixture', async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = 'a'.repeat(64), store = storeFixture(), calls = [];
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
    async threadList(scope) { calls.push(['list', scope]); return wire.list; },
    async threadShow(scope, id) { calls.push(['show', scope, id]); return wire.show; },
    async threadTimeline(scope, id) { calls.push(['timeline', scope, id]); return wire.timeline; },
    async threadAppend(scope, payload) {
      calls.push(['append', scope, payload]);
      const box = createThreadOutbox({ store, scope: namespace, clientId: 'web-profile' });
      assert.equal((await box.readIntent(payload.thread_id, payload.request_id)).input, '  exact\ninput  ');
      return { type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id,
        request_id: payload.request_id, state: 'admitted', dispatch_id: 'dispatch' };
    }, async threadStatus() { throw new Error('unexpected status'); } };
  const panel = await mountThreadPanel(dom.window.document.querySelector('#host'), { cc, boundary, env: dom.window,
    openStore: async () => store, transcriptView: { renderTranscriptTimelineHtml: () => '' } });
  t.after(() => { panel.destroy(); dom.window.close(); });
  dom.window.document.querySelector('[aria-label="Open Existing"]').click();
  await flush(); await flush(); await flush();
  const input = dom.window.document.querySelector('[data-next-message]'); assert.ok(input);
  input.value = '  exact\ninput  '; input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  const send = [...dom.window.document.querySelectorAll('button')].find(button => button.textContent === 'Send');
  assert.ok(send); send.click(); await flush(); await flush();
  const appends = calls.filter(call => call[0] === 'append'); assert.equal(appends.length, 1);
  assert.equal(appends[0][2].thread_id, wire.show.thread_id); assert.equal(appends[0][2].input, '  exact\ninput  ');
  assert.deepEqual(appends[0][2].expected_lead, wire.show.append_target);
  assert.equal(calls.some(call => call[0] === 'show' && call[2] !== wire.show.thread_id), false);
});

test('delayed save survives an ordinary close and immediate reopen on the same scope', async t => {
  const dom = new JSDOM('<div id="first"></div><div id="second"></div>'), namespace = 'b'.repeat(64);
  let release, entered, blocked = false; const ready = new Promise(resolve => { entered = resolve; });
  const store = storeFixture(async next => {
    if (!blocked && [...next.values()].some(value => value?.text === 'latest A')) {
      blocked = true; entered(); await new Promise(resolve => { release = resolve; });
    }
  });
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
    async threadList() { return wire.list; }, async threadShow() { return wire.show; }, async threadTimeline() { return wire.timeline; } };
  const options = { cc, boundary, env: dom.window, openStore: async () => store,
    transcriptView: { renderTranscriptTimelineHtml: () => '' } };
  const first = await mountThreadPanel(dom.window.document.querySelector('#first'), options);
  dom.window.document.querySelector('#first [aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  const input = dom.window.document.querySelector('#first [data-next-message]'); assert.ok(input);
  input.value = 'latest A'; input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await ready;
  let closed = false; const closing = first.destroy().then(() => { closed = true; });
  const second = await mountThreadPanel(dom.window.document.querySelector('#second'), options);
  dom.window.document.querySelector('#second [aria-label="Open Existing"]').click(); await flush(); await flush();
  assert.equal(closed, false); assert.equal(dom.window.document.querySelector('#second [data-next-message]'), null);
  release(); await closing; await flush(); await flush(); await flush();
  assert.equal(dom.window.document.querySelector('#second [data-next-message]').value, 'latest A');
  t.after(async () => { await second.destroy(); dom.window.close(); });
});

test('failed draft save remains visible and recoverable on reopen without sending', async t => {
  const dom = new JSDOM('<div id="first"></div><div id="second"></div>'), namespace = 'c'.repeat(64);
  let fail = true, sends = 0;
  const store = storeFixture(async next => {
    if (fail && [...next.values()].some(value => value?.text === 'unsaved A')) throw new Error('injected failure');
  });
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
    async threadList() { return wire.list; }, async threadShow() { return wire.show; }, async threadTimeline() { return wire.timeline; },
    async threadAppend() { sends++; } };
  const options = { cc, boundary, env: dom.window, openStore: async () => store,
    transcriptView: { renderTranscriptTimelineHtml: () => '' } };
  const first = await mountThreadPanel(dom.window.document.querySelector('#first'), options);
  dom.window.document.querySelector('#first [aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  const input = dom.window.document.querySelector('#first [data-next-message]'); input.value = 'unsaved A';
  input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await flush(); await flush();
  assert.equal(dom.window.document.querySelector('#first [aria-live="polite"]').textContent, 'Draft could not be saved.');
  await first.destroy();
  const second = await mountThreadPanel(dom.window.document.querySelector('#second'), options);
  dom.window.document.querySelector('#second [aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  assert.equal(dom.window.document.querySelector('#second [data-next-message]').value, 'unsaved A');
  assert.equal(dom.window.document.querySelector('#second [aria-live="polite"]').textContent, 'Draft could not be saved.');
  const buttons = [...dom.window.document.querySelectorAll('#second button')];
  assert.equal(buttons.find(button => button.textContent === 'Send').disabled, true);
  fail = false; buttons.find(button => button.textContent === 'Save draft').click(); await flush(); await flush();
  assert.equal(buttons.find(button => button.textContent === 'Send').disabled, false); assert.equal(sends, 0);
  t.after(async () => { await second.destroy(); dom.window.close(); });
});

test('rapid A to B to A waits for the original A save and never restores it into B', async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = 'd'.repeat(64), a = wire.show.thread_id, b = 'thread-b';
  let release, entered, blocked = false; const ready = new Promise(resolve => { entered = resolve; });
  const store = storeFixture(async next => {
    if (!blocked && [...next.values()].some(value => value?.text === 'private A')) {
      blocked = true; entered(); await new Promise(resolve => { release = resolve; });
    }
  });
  const listB = { ...wire.list.threads[0], thread_id: b, canonical_thread_id: b, title: 'B' };
  const showB = { ...wire.show, thread_id: b, canonical_thread_id: b, title: 'B' };
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
    async threadList() { return { ...wire.list, threads: [wire.list.threads[0], listB] }; },
    async threadShow(_scope, id) { return id === a ? wire.show : showB; }, async threadTimeline() { return wire.timeline; } };
  const panel = await mountThreadPanel(dom.window.document.querySelector('#host'), { cc, boundary, env: dom.window,
    openStore: async () => store, transcriptView: { renderTranscriptTimelineHtml: () => '' } });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  const first = dom.window.document.querySelector('[data-next-message]'); first.value = 'private A';
  first.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await ready;
  dom.window.document.querySelector('.threads-back').click();
  dom.window.document.querySelector('[aria-label="Open B"]').click(); await flush(); await flush();
  // B may wait for the underlying transaction, but must never see A's text.
  const bInput = dom.window.document.querySelector('[data-next-message]'); if (bInput) assert.notEqual(bInput.value, 'private A');
  dom.window.document.querySelector('.threads-back').click();
  dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await flush();
  assert.equal(dom.window.document.querySelector('[data-next-message]'), null);
  release(); await flush(); await flush(); await flush();
  assert.equal(dom.window.document.querySelector('[data-next-message]').value, 'private A');
});

test('scope rotation during a delayed close does not restore the old draft into the new scope', async t => {
  const dom = new JSDOM('<div id="first"></div><div id="second"></div>');
  let namespace = 'e'.repeat(64), release, entered, blocked = false, sends = 0;
  const ready = new Promise(resolve => { entered = resolve; });
  const store = storeFixture(async next => {
    if (!blocked && [...next.values()].some(value => value?.text === 'old private draft')) {
      blocked = true; entered(); await new Promise(resolve => { release = resolve; });
    }
  });
  const makeBoundary = () => createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
    async threadList() { return wire.list; }, async threadShow() { return wire.show; }, async threadTimeline() { return wire.timeline; },
    async threadAppend() { sends++; } };
  const options = { cc, env: dom.window, openStore: async () => store, transcriptView: { renderTranscriptTimelineHtml: () => '' } };
  const first = await mountThreadPanel(dom.window.document.querySelector('#first'), { ...options, boundary: makeBoundary() });
  dom.window.document.querySelector('#first [aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  const input = dom.window.document.querySelector('#first [data-next-message]'); input.value = 'old private draft';
  input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await ready;
  const closing = first.destroy(); namespace = 'f'.repeat(64); release(); await closing;
  const second = await mountThreadPanel(dom.window.document.querySelector('#second'), { ...options, boundary: makeBoundary() });
  dom.window.document.querySelector('#second [aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  assert.equal(dom.window.document.querySelector('#second [data-next-message]').value, ''); assert.equal(sends, 0);
  t.after(async () => { await second.destroy(); dom.window.close(); });
});

test('two explicit inputs refresh history and visibly pair each answer by its request ID', async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = '9'.repeat(64), store = storeFixture(), events = [], sends = [];
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; }, async threadList() { return wire.list; },
    async threadShow() { return wire.show; }, async threadTimeline() {
      const last = events.at(-1); return { type: 'thread_ledger.timeline.ok', entries: events.slice(),
        next_key: last ? [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] : null };
    }, async threadAppend(_scope, payload) {
      sends.push(payload);
      const input = { ...wire.timeline.entries[1], subject_id: payload.request_id, request_id: payload.request_id,
        opening_words: payload.input, text: payload.input };
      const reply = { ...wire.timeline.entries[0], subject_id: `answer-${sends.length}`, request_id: payload.request_id,
        opening_words: `answer ${sends.length}`, text: `answer ${sends.length}` };
      events.unshift(reply, input);
      return { type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id, request_id: payload.request_id,
        state: 'answered', dispatch_id: `dispatch-${sends.length}` };
    }, async threadStatus(_scope, threadId, originalRequestId, requestId) {
      return { type: 'thread_ledger.thread.append.status.ok', thread_id: threadId, request_id: requestId,
        original_request_id: originalRequestId, state: 'answered', dispatch_id: `dispatch-${sends.findIndex(item => item.request_id === originalRequestId) + 1}` };
    } };
  const transcriptView = { renderTranscriptTimelineHtml({ transcriptItems }) { return transcriptItems.map(item =>
    `<div data-transcript-key='${JSON.stringify(['', item.id])}'>${item.text}</div>`).join(''); } };
  const panel = await mountThreadPanel(dom.window.document.querySelector('#host'), { cc, boundary, env: dom.window,
    openStore: async () => store, transcriptView });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  const input = dom.window.document.querySelector('[data-next-message]');
  const send = [...dom.window.document.querySelectorAll('button')].find(button => button.textContent === 'Send');
  for (const text of ['first input', 'second input']) {
    input.value = text; input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); send.click();
    await flush(); await flush(); await flush(); await flush();
  }
  assert.equal(sends.length, 2); assert.notEqual(sends[0].request_id, sends[1].request_id);
  const rows = [...dom.window.document.querySelectorAll('[data-transcript-key]')];
  assert.equal(rows.find(row => row.textContent === 'answer 1').nextElementSibling.textContent, 'Reply to: first input');
  assert.equal(rows.find(row => row.textContent === 'answer 2').nextElementSibling.textContent, 'Reply to: second input');
});

test('thread face fails closed when scope cannot be obtained', async () => {
  const dom = new JSDOM('<div id="host"></div>'); let calls = 0;
  const boundary = createThreadShellBoundary({ readScope: async () => null });
  await assert.rejects(mountThreadPanel(dom.window.document.querySelector('#host'), { cc: { threadList() { calls++; } },
    boundary, env: dom.window, openStore: async () => { calls++; } }), /unavailable/);
  assert.equal(calls, 0); dom.window.close();
});

test('minimal unregistered show keeps its original private draft without history, send or redirect', async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = 'a'.repeat(64), store = storeFixture(), calls = [];
  const box = createThreadOutbox({ store, scope: namespace, clientId: 'web-profile' });
  await box.saveDraft(wire.show.thread_id, 'private draft');
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
    async threadList() { return wire.list; }, async threadShow(_scope, id) { calls.push(['show', id]);
      return { type: 'thread_ledger.thread.show.ok', thread_id: id, state: 'unregistered' }; },
    async threadTimeline() { calls.push(['timeline']); }, async threadAppend() { calls.push(['append']); } };
  const panel = await mountThreadPanel(dom.window.document.querySelector('#host'), { cc, boundary, env: dom.window,
    openStore: async () => store, transcriptView: { renderTranscriptTimelineHtml: () => '' } });
  t.after(() => { panel.destroy(); dom.window.close(); });
  dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  assert.equal(dom.window.document.querySelector('.threads-title strong').textContent, 'Thread unavailable');
  assert.equal(dom.window.document.querySelector('[data-next-message]').value, 'private draft');
  const send = [...dom.window.document.querySelectorAll('button')].find(button => button.textContent === 'Send');
  assert.equal(send.disabled, true); send.click(); await flush();
  assert.deepEqual(calls, [['show', wire.show.thread_id]]);
  assert.equal(await box.readDraft(wire.show.thread_id), 'private draft');
});
