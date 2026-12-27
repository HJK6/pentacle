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
    openStore: async () => store });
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
  const options = { cc, boundary, env: dom.window, openStore: async () => store };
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
  const options = { cc, boundary, env: dom.window, openStore: async () => store };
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
    openStore: async () => store });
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
  const options = { cc, env: dom.window, openStore: async () => store };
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

test('two explicit inputs refresh history and keep the request ID on each answer without repeating input', async t => {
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
  const panel = await mountThreadPanel(dom.window.document.querySelector('#host'), { cc, boundary, env: dom.window,
    openStore: async () => store });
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
  assert.equal(rows.find(row => row.querySelector('.slot-chat-line')?.textContent.trim() === 'answer 1').dataset.threadRequestId, sends[0].request_id);
  assert.equal(rows.find(row => row.querySelector('.slot-chat-line')?.textContent.trim() === 'answer 2').dataset.threadRequestId, sends[1].request_id);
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
    openStore: async () => store });
  t.after(() => { panel.destroy(); dom.window.close(); });
  dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  assert.equal(dom.window.document.querySelector('.next-chat-title span').textContent, 'Thread unavailable');
  assert.equal(dom.window.document.querySelector('[data-next-message]').value, 'private draft');
  const send = [...dom.window.document.querySelectorAll('button')].find(button => button.textContent === 'Send');
  assert.equal(send.disabled, true); send.click(); await flush();
  assert.deepEqual(calls, [['show', wire.show.thread_id]]);
  assert.equal(await box.readDraft(wire.show.thread_id), 'private draft');
});

// Exercise the mounted composer, browser adapter and scoped server handlers
// together. Only the daemon, authenticated socket and storage are fixtures.
const { buildCc } = require('../renderer/web_cc');
const { createThreadRpc } = require('../server/thread_rpc');
const appendV2 = 'thread_ledger.thread.append.v2';
const lookupV2 = 'thread_ledger.thread.append.status.v2';
const pendingV2 = 'thread_ledger.thread.pending.v2';
const threadId = wire.show.thread_id;
const noLead = { ...wire.show, append_protocol: 'composite_v2', lead: null, lead_qualifies: false, append_target: null };

const chatView = require('esbuild').buildSync({
  entryPoints: [require.resolve('../renderer/src/shared_transcript_view.ts')],
  bundle: true, format: 'iife', globalName: 'chatView', platform: 'browser', write: false,
}).outputFiles[0].text;

async function recordPanel(t, { store = storeFixture(), namespace = 'a'.repeat(64), show = () => noLead,
  reply = () => ({}), list = wire.list, select = true, onRevoke, onNavigate, onScopeCheck, media = {}, timeline = () => wire.timeline,
  mount = mountThreadPanel, recorderOptions } = {}) {
  const dom = new JSDOM('<div id="host"></div>', { runScripts: 'outside-only' }), env = dom.window, doc = env.document;
  env.eval(chatView); env.PentacleChatView = env.chatView;
  const timers = new Set(), frames = [], sender = {}, connectionState = { open: true, epoch: 1 };
  env.setTimeout = fn => { timers.add(fn); return fn; };
  env.clearTimeout = fn => timers.delete(fn);
  const authority = { isCurrent: (s, ns) => s === sender && ns === namespace && connectionState.open };
  const rpc = createThreadRpc({ authority, client: { _ws: {}, _socketGeneration: 1,
    async sendCommand(frame, prefix, options) {
      options.beforeSend(); frames.push(frame);
      if (frame.type === 'thread_ledger.thread.list') return typeof list === 'function' ? list() : list;
      if (frame.type === 'thread_ledger.thread.show') return show(frame);
      if (frame.type === 'thread_ledger.timeline') {
        const page = await timeline(frame);
        return page?.type === 'thread_ledger.timeline.ok' ? { has_more: false, ...page } : page;
      }
      if (frame.type === 'assistant.owed.checkins') return {type:'assistant.owed.checkins.ok',as_of:'2030-01-01T10:00:00Z',checkins:[]};
      return { type: prefix + '.ok', thread_id: threadId, request_id: options.requestId,
        ...(frame.type === pendingV2 ? { pending: [], next_key: null } : {}), ...await reply(frame) };
    } } });
  const cc = buildCc({ connectionState, on() {}, fire() {},
    call(channel, ...args) {
      if (channel === 'thread-scope:get') { onScopeCheck?.(); return Promise.resolve({ namespace }); }
      return rpc[channel.split(':')[1]]({ sender }, ...args);
    } }, {});
  const panel = await mount(doc.querySelector('#host'), { cc: {...cc, ...media}, env, onRevoke, onNavigate,
    boundary: createThreadShellBoundary({ readScope: cc.threadScopeGet }),
    openStore: async () => store, recorderOptions,
    icons: { threads: '<svg data-test-thread></svg>' } });
  async function close() { await panel.destroy(); env.close(); }
  t.after(close);
  if (select) doc.querySelector('[aria-label="Open Existing"]').click();
  await flush();
  const button = label => [...doc.querySelectorAll('button')].find(b => !b.hidden && (b.textContent === label || b.getAttribute('aria-label') === label || (label === 'Retry' && b.getAttribute('aria-label') === 'Retry sending')));
  const input = doc.querySelector('[data-next-message]');
  return { doc, frames, close, button, input, connectionState, store,
    box: createThreadOutbox({ store, scope: namespace, clientId: 'web-profile' }),
    calls: type => frames.filter(f => f.type === type),
    async refresh() {
      for (const fn of [...timers]) if (timers.delete(fn)) await fn();
      await flush();
    },
    async send(text) {
      input.value = text; input.dispatchEvent(new env.Event('input', { bubbles: true }));
      button('Send').click(); await flush();
    } };
}

const startV2 = 'thread_ledger.thread.start.v2';
const startStatus = 'thread_ledger.thread.start.status.v2';
test('blank composer recovers the first message by ID after losing its thread ID', async t => {
  const store = storeFixture(), input = '  Exact first\nmessage  ';
  const page = await recordPanel(t, { store, select: false, list: { ...wire.list, threads: [], start_protocol: 'composite_v2' },
    reply: async () => { throw new Error('Lost acknowledgment'); } });
  assert.ok(page.button('New thread'));
  page.button('New thread').click(); await flush();
  const box = page.doc.querySelector('[aria-label="First message"]');
  box.value = input; box.dispatchEvent(new page.doc.defaultView.Event('input')); await flush();
  page.button('Send').click(); await flush();
  const [sent] = page.calls(startV2);
  assert.deepEqual(sent, { type: startV2, request_id: sent.request_id, input });
  assert.equal(page.button('Retry'), undefined);
  await page.close();
  const restored = await recordPanel(t, { store, select: false,
    reply: frame => ({ original_request_id: frame.original_request_id, state: 'saved', dispatch_id: 'route' }) });
  assert.equal(restored.calls(startV2).length, 0);
  const [read] = restored.calls(startStatus);
  assert.equal(read.original_request_id, sent.request_id);
  assert.notEqual(read.request_id, sent.request_id);
  assert.ok(restored.doc.querySelector('[aria-label="Open Existing"]'));
  assert.equal(restored.button('New thread'), undefined);
});

function timelinePage(entries, hasMore = false) {
  const last = entries.at(-1);
  return { ...wire.timeline, entries, has_more: hasMore, next_key: last
    ? [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] : null };
}

function threadEvent(detail, sequence, openingWords, happenedAt = '2026-12-20T02:00:00Z') {
  return { subject_kind: 'thread_event', entry_kind: 'thread_event', subject_stream: '',
    subject_id: String(sequence), happened_at: happenedAt, author: 'fixture:desk',
    pointer: { thread_id: threadId, sequence, actor_generation: 'fixture-desk-generation' },
    opening_words: openingWords, detail, source_missing: false };
}

test('Chat presentation applies to a newly opened lead-only thread and to older metadata-only pages', async t => {
  const opening = threadEvent('opened', 63, wire.show.title);
  const lead = threadEvent('lead_set', 64, 'fixture:lead @ fixture-original-generation', '2026-12-20T02:00:01Z');
  const replaced = threadEvent('lead_set', 65, 'fixture:other @ fixture-other-generation replaces fixture:lead @ fixture-original-generation',
    '2026-12-20T04:00:00Z');
  const cleared = threadEvent('lead_cleared', 66, 'fixture:other @ fixture-other-generation', '2026-12-20T04:00:01Z');
  const message = { ...wire.timeline.entries[0], text: 'Read [the receipt](https://fixture.invalid/receipt).',
    full_text: true, opening_words: 'Preview' };
  const literal = { ...wire.timeline.entries[1], detail: 'opened', full_text: true, text: wire.show.title };
  const warning = { ...threadEvent('notice', 67, 'Original source notice', '2026-12-20T04:00:02Z'), source_missing: true };
  let started = false, refreshed = false;
  const list = { ...wire.list, threads: [], start_protocol: 'composite_v2' };
  const page = await openFirstMessage(t, {
    list, show: () => wire.show,
    reply(frame) {
      assert.equal(frame.type, startV2);
      started = true;
      list.threads = wire.list.threads;
      return { state: 'saved', dispatch_id: 'first' };
    },
    timeline({ after_key: after }) {
      if (after) return timelinePage([lead, opening]);
      return timelinePage(refreshed ? [warning, cleared, replaced, message, literal] : [message, literal], true);
    },
  });
  await page.edit(wire.show.title);
  page.button('Send').click();
  await flush();
  assert.equal(started, true);
  const history = page.doc.querySelector('.thread-inner');
  assert.ok(history);
  const earlier = page.button('Show earlier messages');
  const before = [...history.querySelectorAll('[data-transcript-key]')].map(row => row.dataset.transcriptKey);
  earlier.click(); await flush();
  assert.deepEqual([...history.querySelectorAll('[data-transcript-key]')].map(row => row.dataset.transcriptKey), before);
  assert.deepEqual(page.calls('thread_ledger.timeline').at(-1).after_key, timelinePage([literal]).next_key);
  assert.equal(page.calls('thread_ledger.timeline').filter(call => call.after_key).length, 1);
  assert.equal(earlier.hidden, true);
  refreshed = true; await page.refresh();
  assert.match(history.textContent, /Thread lead changed/);
  assert.match(history.textContent, /Thread lead removed/);
  assert.match(history.textContent, /Original source notice/);
  assert.match(history.textContent, /Source unavailable/);
  assert.doesNotMatch(history.textContent, /fixture-(original|other)-generation/);
  assert.equal(history.querySelectorAll('.slot-chat-copy-btn').length, 2);
  assert.equal(history.querySelector('.slot-chat-user-bubble').textContent, wire.show.title);
  assert.equal(history.querySelector('a').getAttribute('href'), 'https://fixture.invalid/receipt');
  assert.ok(history.querySelector('[title="2026-12-20T04:00:00Z"]'));
});

test('a delayed record joins its saved bubble by request and retains its position through a timeout', async t => {
  const timestamp = n => new Date(Date.UTC(2026, 11, 20, 3, 0, n)).toISOString();
  const base = Array.from({ length: 12 }, (_, n) => ({
    ...wire.timeline.entries[0], subject_id: 'base-' + n, happened_at: timestamp(n), full_text: true,
    text: 'Answer ' + n,
  })).reverse();
  let entries = base, delayed, fail = false;
  const page = await recordPanel(t, {
    timeline() {
      if (fail) throw Object.assign(new Error('fixture timeout'), { code: 'thread_read_timeout' });
      return timelinePage(entries);
    },
    reply: frame => frame.type === appendV2 ? new Promise(resolve => { delayed = resolve; }) : {},
  });
  await page.send('One exact message'); await flush();
  const [sent] = page.calls(appendV2);
  assert.ok(sent && delayed);
  const scroller = page.doc.querySelector('.threads-history'), history = scroller.querySelector('.thread-inner');
  const bubble = () => history.querySelector('.slot-chat-row.is-user');
  const pending = bubble(), key = pending.dataset.transcriptKey;
  assert.match(pending.textContent, /Sending/);
  const rowHeight = row => row.matches('.is-user') ? 240 : 30;
  const rows = () => [...history.querySelectorAll('[data-transcript-key]')];
  Object.defineProperties(scroller, {
    clientHeight: { value: 100 },
    scrollHeight: { get: () => rows().reduce((height, row) => height + rowHeight(row), 0) },
  });
  scroller.getBoundingClientRect = () => ({ top: 0, bottom: 100 });
  const box = scroller.ownerDocument.defaultView.HTMLElement.prototype.getBoundingClientRect;
  t.mock.method(scroller.ownerDocument.defaultView.HTMLElement.prototype, 'getBoundingClientRect', function () {
    if (!history.contains(this) || !this.dataset.transcriptKey) return box.call(this);
    const visible = rows(), height = rowHeight(this);
    const top = visible.slice(0, visible.indexOf(this)).reduce((sum, row) => sum + rowHeight(row), 0) - scroller.scrollTop;
    return { top, bottom: top + height, width: 300, height };
  });
  scroller.scrollTop = 390;
  fail = true; await page.refresh();
  const timedOut = { sameBubble: bubble() === pending, notice: /History unavailable|Retry/.test(history.textContent), top: scroller.scrollTop };
  fail = false;
  entries = [{ ...wire.timeline.entries[1], subject_id: 'ledger-id', request_id: sent.request_id,
    happened_at: timestamp(13), full_text: true, text: sent.input },
    { ...base[0], subject_id: 'live-answer', happened_at: timestamp(12), text: 'Another answer' }, ...base];
  await page.refresh();
  assert.equal(bubble().dataset.transcriptKey, key);
  assert.deepEqual(timedOut, { sameBubble: true, notice: false, top: 390 });
  assert.equal(bubble(), pending);
  assert.match(bubble().textContent, /Sent/);
  assert.equal(scroller.scrollTop, 420);
  delayed({ state: 'saved', dispatch_id: 'same-record' }); await flush();
  assert.equal(history.querySelectorAll('.slot-chat-row.is-user').length, 1);
  assert.equal(bubble(), pending);
  assert.equal(page.calls(appendV2).length, 1);
});

test('distinct saved subjects with the same request ID keep both messages and keys', async t => {
  const request = 'shared-request-id';
  const input = { ...wire.timeline.entries[1], subject_id: request, request_id: request, full_text: true };
  const other = { ...input, subject_stream: 'thread:thr-eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
    happened_at: '2026-12-20T02:59:00Z', text: 'Earlier merged message' };
  const page = await recordPanel(t, { timeline: () => timelinePage([{ ...input, text: request }, other]) });
  const rows = [...page.doc.querySelectorAll('.thread-inner .slot-chat-row.is-user')];
  assert.deepEqual(rows.map(row => row.querySelector('.slot-chat-user-bubble').textContent), [other.text, request]);
  assert.equal(new Set(rows.map(row => row.dataset.transcriptKey)).size, 2);
  assert.ok(rows.every(row => row.dataset.threadRequestId === request));
  await page.refresh();
  assert.deepEqual([...page.doc.querySelectorAll('.thread-inner .slot-chat-row.is-user')], rows);
});

const failedLabels = page => [...page.doc.querySelectorAll('.threads-history .slot-chat-send-status')];
const writes = page => page.frames.filter(frame => !/thread\.(list|show|status|pending\.v2)$|\.timeline$|owed\.checkins$/.test(frame.type));

test('a fresh browser labels only the undelivered message through paging, reconnect, reopening and a switch of thread', async t => {
  const other = 'thr-eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee';
  const input = (id, at, extra) => ({ ...wire.timeline.entries[1], subject_id: id, request_id: id, happened_at: at,
    text: 'Same words', opening_words: 'Same words', ...extra });
  const delivered = input('delivered', '2026-12-20T03:00:05Z');
  const failed = input('undelivered', '2026-12-20T03:00:01Z', { delivery: 'not_delivered' });
  let dropped = false;
  const unknown = input('unknown', '2026-12-20T03:00:02Z', { delivery: 'later-state' });
  const options = { show: ({ thread_id: id }) => id === other ? { ...noLead, thread_id: other, canonical_thread_id: other, title: 'Prior' } : noLead,
    list: { ...wire.list, threads: wire.list.threads.map(row => ({ ...row, state: 'open', merged_into: null, canonical_thread_id: row.thread_id })) },
    timeline({ thread, after_key: after }) {
      if (dropped) throw Object.assign(new Error('fixture timeout'), { code: 'thread_read_timeout' });
      if (thread === other) return timelinePage([{ ...delivered, subject_stream: 'thread:' + other }]);
      if (after) return timelinePage(after[1] === 'undelivered' ? [] : [unknown, failed]);
      return timelinePage([delivered], true);
    } };
  const exact = page => {
    const [label, ...rest] = failedLabels(page);
    assert.equal(rest.length, 0);
    assert.equal(label.textContent.replace(/^!/, '').trim(), 'Not delivered');
    assert.equal(label.closest('[data-transcript-key]').querySelector('[data-thread-request-id]')?.dataset.threadRequestId
      ?? label.closest('[data-thread-request-id]').dataset.threadRequestId, 'undelivered');
    assert.equal(label.querySelector('button'), null);
    assert.deepEqual(writes(page), []);
  };
  const store = storeFixture();
  let page = await recordPanel(t, { ...options, store });
  assert.equal(failedLabels(page).length, 0);
  page.button('Show earlier messages').click(); await flush();
  exact(page);
  await page.refresh();
  exact(page);
  dropped = true; await page.refresh();
  dropped = false; await page.refresh();
  exact(page);
  page.doc.querySelector('.threads-back').click();
  page.doc.querySelector('[aria-label="Open Prior"]').click(); await flush();
  assert.equal(failedLabels(page).length, 0);
  await page.close();
  page = await recordPanel(t, { ...options, store });
  page.button('Show earlier messages').click(); await flush();
  exact(page);
  assert.deepEqual(await page.box.records.list(threadId), []);
});

test('a late undelivered page cannot label another thread', async t => {
  const other = 'thr-eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee';
  const row = { ...wire.timeline.entries[1], delivery: 'not_delivered' };
  let release;
  const page = await recordPanel(t, {
    show: ({ thread_id: id }) => ({ ...noLead, thread_id: id, canonical_thread_id: id }),
    list: { ...wire.list, threads: wire.list.threads.map(item => ({ ...item, state: 'open', merged_into: null, canonical_thread_id: item.thread_id })) },
    timeline: ({ thread }) => thread === other ? timelinePage([{ ...row, delivery: undefined, subject_stream: 'thread:' + other }])
      : new Promise(resolve => { release = () => resolve(timelinePage([row])); }),
  });
  page.doc.querySelector('.threads-back').click();
  page.doc.querySelector('[aria-label="Open Prior"]').click(); await flush();
  release(); await flush();
  assert.equal(page.doc.querySelectorAll('.threads-history .slot-chat-row.is-user').length, 1);
  assert.equal(failedLabels(page).length, 0);
});

test('a browser that holds the undelivered request keeps its Retry card beside the labelled row', async t => {
  const appendV1 = 'thread_ledger.thread.append.v1', statusV1 = 'thread_ledger.thread.append.status';
  const first = await recordPanel(t, { show: () => wire.show, reply: () => ({ state: 'admitted', dispatch_id: 'held' }) });
  await first.send('Held here');
  const [sent] = first.calls(appendV1);
  await first.close();
  const row = { ...wire.timeline.entries[1], subject_id: sent.request_id, request_id: sent.request_id, text: sent.input,
    opening_words: sent.input, delivery: 'not_delivered' };
  const page = await recordPanel(t, { store: first.store, show: () => wire.show, timeline: () => timelinePage([row]),
    reply: frame => frame.type === statusV1 ? { original_request_id: sent.request_id, state: 'not_delivered', dispatch_id: 'held' } : {} });
  await flush();
  const card = page.doc.querySelector('.thread-recovery-card');
  assert.match(card.textContent, /Not delivered/);
  assert.ok([...card.querySelectorAll('button')].some(button => button.textContent === 'Retry' && !button.hidden));
  const [label, ...rest] = failedLabels(page);
  assert.equal(rest.length, 0);
  assert.match(label.textContent, /Not delivered/);
  assert.equal(label.querySelector('button'), null);
  assert.equal(page.calls(appendV1).length, 0);
});

for (const route of ['show', 'timeline']) {
  test('authenticated ' + route + ' denial clears verified history and composer', async t => {
    const revoked = [];
    let denied = false;
    const refuse = () => { throw Object.assign(new Error('Thread unavailable'), { code: 'thread_unavailable' }); };
    const page = await recordPanel(t, {
      onRevoke: id => revoked.push(id),
      show: () => denied && route === 'show' ? refuse() : noLead,
      timeline: () => denied && route === 'timeline' ? refuse() : wire.timeline,
    });
    const row = page.doc.querySelector('.thread-inner [data-transcript-key]');
    assert.ok(row);
    assert.ok(page.input);
    const selection = page.doc.defaultView.getSelection();
    selection.selectAllChildren(row);
    assert.equal(selection.isCollapsed, false);
    denied = true;
    assert.deepEqual(revoked, []);
    if (route === 'show') await page.send('Preserve the draft without dispatch');
    else await page.refresh();
    assert.deepEqual(revoked, [threadId], 'retire any open or loading picture for this selection');
    assert.equal(page.doc.querySelector('.thread-inner [data-transcript-key]'), null);
    assert.equal(page.doc.querySelector('[data-next-message]'), null);
    assert.equal(page.calls(appendV2).length, 0);
  });
}

test('Deferred sends once only when the current show advertises V2 admission', async t => {
  const page = await recordPanel(t, { show: () => ({ ...noLead, state: 'parked' }),
    reply: frame => frame.type === appendV2 ? { state: 'saved', dispatch_id: 'wake' } : {} });
  await page.send('Quick question');
  assert.equal(page.calls(appendV2).length, 1);
  assert.equal(page.calls('thread_ledger.thread.append.v1').length, 0);
  assert.ok(page.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
});

test('two tabs and rapid Enter plus click claim one restored draft, a later edit can repeat it', async t => {
  const store = storeFixture();
  const box = createThreadOutbox({ store, scope: 'a'.repeat(64), clientId: 'web-profile' });
  await box.saveDraft(threadId, 'same words');
  const options = { store, reply: () => ({ state: 'saved', dispatch_id: 'one' }) };
  const a = await recordPanel(t, options), b = await recordPanel(t, options);
  for (const tab of [a, b]) {
    tab.input.dispatchEvent(new tab.doc.defaultView.KeyboardEvent('keydown', {key: 'Enter'}));
    tab.button('Send').click();
  }
  await flush();
  assert.equal(a.calls(appendV2).length + b.calls(appendV2).length, 1);
  assert.equal((await box.records.list(threadId)).length, 1);
  assert.equal(a.input.value, ''); assert.equal(b.input.value, '');
  await a.send('same words');
  assert.equal((await box.records.list(threadId)).length, 2);
});

test('a burst of typing saves the submitted revision and the next draft without waiting for every keystroke', async t => {
  const drafts = [];
  const store = storeFixture(async (next, old) => {
    for (const [key, row] of next) {
      if (row?.text && row.version !== old.get(key)?.version) drafts.push(row.text);
    }
  });
  const page = await recordPanel(t, { store, reply: () => ({ state: 'saved', dispatch_id: 'one' }) });
  const edit = text => {
    page.input.value = text;
    page.input.dispatchEvent(new page.doc.defaultView.Event('input', { bubbles: true }));
  };
  for (const text of ['a', 'an', 'ans', 'answer']) edit(text);
  page.button('Send').click();
  edit('next draft');
  await flush();
  assert.deepEqual(drafts, ['answer', 'next draft']);
  assert.deepEqual(page.calls(appendV2).map(frame => frame.input), ['answer']);
  assert.equal(page.input.value, 'next draft');
  assert.equal(await page.box.readDraft(threadId), 'next draft');
});

test('Chat renders one inline send through early history, late receipt and Working', async t => {
  let release, saved;
  const page = await recordPanel(t, { timeline: () => saved || wire.timeline, reply(frame) {
    if (frame.type === appendV2) return new Promise(resolve => { release = () => resolve({ state: 'saved', dispatch_id: 'one' }); });
    if (frame.type === lookupV2) throw Error('not available');
  } });
  await page.send('a single send');
  const [sent] = page.calls(appendV2);
  assert.ok(page.doc.querySelector('.slot-chat-row.is-user .slot-chat-send-status.is-sending .next-send-glyph'));
  assert.equal(page.doc.querySelector('.thread-recovery-card'), null);
  const input = { ...wire.timeline.entries[1], request_id: sent.request_id, subject_id: sent.request_id,
    text: sent.input, opening_words: sent.input, happened_at: '2026-12-20T04:00:00Z' };
  saved = {...wire.timeline, entries: [input, ...wire.timeline.entries]};
  await page.refresh();
  assert.equal(page.doc.body.textContent.split(sent.input).length, 2);
  release(); await flush();
  assert.ok(page.doc.querySelector('.slot-chat-send-status.is-sent'));
  assert.ok(page.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
  assert.equal(page.calls(appendV2).length, 1);
});

test('thread header uses the Threads icon and replies omit raw identities and quotes', async t => {
  const page = await recordPanel(t);
  assert.equal(page.doc.querySelector('.card-head .threads-mark path')?.getAttribute('d'), require('../pentacle-chat-core/src/services/threadMarks.ts').threadMarks(wire.list.threads.map(row => row.thread_id)).get(threadId));
  assert.doesNotMatch(page.doc.body.textContent, /localhost:seat-b|Reply to:/);
});

test('Active without a lead sends an exact V2 record from the mounted web composer', async t => {
  const page = await recordPanel(t, { reply: frame => frame.type === appendV2
    ? { state: 'saved', dispatch_id: 'route' } : {} });
  await page.send('  first\nsecond  ');
  assert.equal(page.calls(appendV2).length, 1);
  const [frame] = page.calls(appendV2);
  assert.deepEqual(frame, { type: appendV2, thread_id: threadId, request_id: frame.request_id, input: '  first\nsecond  ' });
  assert.equal((await page.box.records.list(threadId))[0].intent.input, frame.input);
  assert.equal(page.input.value, '');
  assert.equal(page.calls('thread_ledger.timeline').length, 2, 're-read the saved message before the periodic refresh');
  assert.match(page.doc.body.textContent, /Sent/);
  assert.ok(page.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
  assert.equal(page.button('Retry'), undefined);
  assert.equal(page.calls('thread_ledger.thread.append.v1').length, 0);
  for (const show of page.calls('thread_ledger.thread.show')) {
    assert.equal(show.include_context, true);
    assert.equal(show.append_protocol, 'composite_v2');
  }
});

test('cold start reads pending work beyond the first authorized page without a local outbox', async t => {
  const page = await recordPanel(t, { reply: frame => frame.after_key === 7
    ? { pending: [{ thread_id: threadId, request_id: 'from-phone', dispatch_id: 'route', state: 'saved' }], next_key: null }
    : { pending: [], next_key: 7 } });
  assert.deepEqual(page.calls(pendingV2).map(frame => frame.after_key), [undefined, 7]);
  assert.match(page.doc.body.textContent, /Sent/);
  assert.ok(page.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
  assert.equal(page.calls(appendV2).length, 0);
});

test('a missing append recovers only the immutable frame after backoff', async t => {
  let now = Date.now(), attempts = 0;
  t.mock.method(Date, 'now', () => now);
  const page = await recordPanel(t, { reply(frame) {
    if (frame.type === lookupV2) return { original_request_id: frame.original_request_id, state: 'unknown' };
    if (frame.type === appendV2) {
      if (++attempts === 1) throw new Error('frame lost');
      return { state: 'saved', dispatch_id: 'one' };
    }
  } });
  await page.send('  exact original  ');
  const [original] = page.calls(appendV2);
  await page.refresh();
  assert.equal(attempts, 1);
  now += 5000;
  await page.refresh();
  assert.deepEqual(page.calls(appendV2), [original, original]);
  assert.match(page.doc.body.textContent, /Sent/);
  now += 60000;
  await page.refresh();
  assert.equal(attempts, 2);
});

test('recovery requires a correlated miss and the same Closed revision', async t => {
  let now = Date.now(), revision = 'original', valid = false;
  t.mock.method(Date, 'now', () => now);
  const page = await recordPanel(t, {
    show: () => ({ ...noLead, state: 'finished', revision, closed_protocol: 'composite_v2',
      append_protocol: 'composite_v1', pending_protocol: 'composite_v2' }),
    reply(frame) {
      if (frame.type === lookupV2) return {original_request_id: valid ? frame.original_request_id : 'wrong', state:'unknown'};
      if (frame.type === appendV2) throw new Error('lost');
    },
  });
  await page.send('Private local text');
  await page.refresh(); now += 60000; await page.refresh();
  assert.equal(page.calls(appendV2).length, 1);
  valid = true;
  await page.refresh(); revision = 'changed'; now += 60000; await page.refresh();
  assert.equal(page.calls(appendV2).length, 1);
  assert.equal(page.calls(startV2).length, 0);
});

test('a lost acknowledgment survives restart and account switch. Only fresh status reads follow', async t => {
  const first = await recordPanel(t, { reply(frame) {
    if (frame.type === appendV2) throw new Error('connection lost');
  } });
  await first.send('private original');
  const [original] = first.calls(appendV2);
  assert.ok(original);
  assert.match(first.doc.body.textContent, /Sending/);
  assert.equal(first.button('Retry'), undefined);
  await first.close();

  const other = await recordPanel(t, { store: first.store, namespace: 'b'.repeat(64) });
  assert.doesNotMatch(other.doc.body.textContent, /private original|Sending/);
  assert.equal(other.calls(lookupV2).length, 0);
  assert.equal(other.input.value, '');
  await other.close();

  let state = 'unknown';
  const restarted = await recordPanel(t, { store: first.store, reply(frame) {
    if (frame.type === lookupV2) return { original_request_id: original.request_id, state,
      ...(state !== 'unknown' ? { dispatch_id: 'route' } : {}) };
  } });
  assert.match(restarted.doc.body.textContent, /private original/);
  assert.match(restarted.doc.body.textContent, /Sending/);
  assert.equal(restarted.button('Retry'), undefined);
  state = 'saved'; await restarted.refresh();
  assert.match(restarted.doc.body.textContent, /Sent/);
  assert.ok(restarted.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
  state = 'unknown'; await restarted.refresh();
  assert.match(restarted.doc.body.textContent, /Sent/);
  assert.doesNotMatch(restarted.doc.body.textContent, /Sending/);
  state = 'answered'; await restarted.refresh();
  assert.match(restarted.doc.body.textContent, /Sent/);
  assert.equal(restarted.doc.querySelector('.next-working-time').parentNode.hidden, true);
  assert.equal(restarted.calls(appendV2).length, 0);
  assert.equal(restarted.calls('thread_ledger.thread.append.v1').length, 0);
  const reads = restarted.calls(lookupV2);
  assert.equal(reads.length, 4);
  assert.equal(new Set(reads.map(frame => frame.request_id)).size, 4);
  for (const frame of reads) {
    assert.equal(frame.original_request_id, original.request_id);
    assert.notEqual(frame.request_id, original.request_id);
    assert.equal('input' in frame, false);
  }
});

test('offline preflight permits only explicit same-ID Retry with the exact original body', async t => {
  const first = await recordPanel(t);
  Object.defineProperty(first.doc.defaultView.navigator, 'onLine', { value: false });
  await first.send('  offline\noriginal  ');
  assert.equal(first.calls(appendV2).length, 0);
  assert.match(first.doc.body.textContent, /Failed/);
  assert.ok(first.button('Retry').querySelector('svg'));
  const [saved] = await first.box.records.list(threadId);
  assert.equal(saved.state, 'not_submitted');
  assert.equal(saved.intent.input, '  offline\noriginal  ');
  await first.refresh(); assert.equal(first.calls(lookupV2).length, 0);
  await first.close();

  const resumed = await recordPanel(t, { store: first.store, reply(frame) {
    if (frame.type === appendV2) return { state: 'saved', dispatch_id: 'route' };
  } });
  assert.equal(resumed.calls(appendV2).length, 0);
  assert.equal(resumed.calls(lookupV2).length, 0);
  const retry = resumed.button('Retry');
  retry.click(); retry.click(); await flush();
  assert.deepEqual(resumed.calls(appendV2), [saved.intent]);
  assert.equal('retry_of' in saved.intent, false);
  assert.equal(resumed.button('Retry'), undefined);
  assert.match(resumed.doc.body.textContent, /Sent/);
});

test('Chat discard removes only the unsent turn and cannot race a retry into a second send', async t => {
  const page = await recordPanel(t);
  Object.defineProperty(page.doc.defaultView.navigator, 'onLine', { value: false });
  await page.send('Remove this one');
  await page.send('Leave this one');
  const cancel = page.doc.querySelector('[aria-label="Cancel and delete"]');
  assert.ok(cancel);
  cancel.click(); await flush();
  assert.deepEqual((await page.box.records.list(threadId)).map(row => row.intent.input), ['Leave this one']);
  assert.equal(page.calls(appendV2).length, 0);
  assert.doesNotMatch(page.doc.body.textContent, /Remove this one/);
  assert.ok(page.button('Retry'));
});

const finished = (revision = 'rev') => ({ ...noLead, state: 'finished', revision, closed_protocol: 'composite_v2',
  append_protocol: 'composite_v1', pending_protocol: 'composite_v2', media_protocol: 'thread_media_v1' });
const openAgain = () => ({ ...noLead, pending_protocol: 'composite_v2', media_protocol: 'thread_media_v1' });
const reopens = revision => ({ route: 'reopen', expected_revision: revision });

// The service checks the revision and reopens in the transaction that saves the message.
function lifecycleService(state = finished()) {
  const service = { state, saved: [], beforeAppend() {}, show: () => service.state,
    timeline: () => timelinePage(service.saved.map((sent, n) => ({ ...wire.timeline.entries[1], subject_id: sent.request_id,
      request_id: sent.request_id, text: sent.input, opening_words: sent.input,
      happened_at: `2026-12-20T03:00:${10 + n}Z` })).reverse()),
    media: { chatUploadBlob: async () => uploaded, chatTranscribeBlob: async () => ({ ok: true, text: 'Spoken words' }) },
    reply(frame) {
      if (frame.type === lookupV2) {
        const found = service.saved.find(item => item.request_id === frame.original_request_id);
        return { original_request_id: frame.original_request_id, state: found ? 'saved' : 'unknown',
          ...(found && { dispatch_id: 'route', ...(found.closed_decision && { destination_thread_id: threadId }) }) };
      }
      if (frame.type !== appendV2) return {};
      service.beforeAppend();
      const decision = frame.closed_decision;
      if (decision ? service.state.state !== 'finished' || service.state.revision !== decision.expected_revision
        : service.state.state === 'finished')
        throw { type: appendV2 + '.error', request_id: frame.request_id,
          error_code: decision ? 'thread_revision_conflict' : 'thread_transition_invalid' };
      service.saved.push(frame); service.state = openAgain();
      return { state: 'saved', dispatch_id: 'route', ...(decision && { destination_thread_id: threadId }) };
    } };
  return service;
}
const threadUsers = page => [...page.doc.querySelectorAll('.threads-history .slot-chat-row.is-user')];

for (const kind of ['text', 'photo', 'voice']) {
  test(`${kind} sent in a finished thread continues that thread without a choice`, async t => {
    const service = lifecycleService();
    const page = await recordPanel(t, { ...service });
    assert.equal(page.doc.querySelector('select'), null);
    if (kind === 'voice') {
      const env = installVoiceCapture(page);
      page.input.dispatchEvent(new env.Event('input')); await flush();
      page.doc.querySelector('[data-next-mic]').click(); await flush();
      page.doc.querySelector('[data-next-voice-send]').click();
      for (let i = 0; i < 30 && !page.calls(appendV2).length; i++) await flush();
    } else {
      if (kind === 'photo') await pickPhoto(page);
      await page.send('One more thing');
      for (let i = 0; i < 30 && !page.calls(appendV2).length; i++) await flush();
    }
    await flush();
    const [sent, ...rest] = page.calls(appendV2);
    assert.deepEqual(rest, []);
    assert.equal(sent.thread_id, threadId);
    assert.equal(sent.input, kind === 'voice' ? 'Spoken words' : 'One more thing');
    assert.deepEqual(sent.closed_decision, reopens('rev'));
    assert.deepEqual(sent.attachments, kind === 'photo' ? [savedImage] : undefined);
    assert.equal(!!sent.voice, kind === 'voice');
    assert.equal(service.saved.length, 1);
    const [stored] = await page.box.records.list(threadId);
    assert.deepEqual([stored.state, stored.intent.request_id], ['saved', sent.request_id]);
    assert.equal(threadUsers(page).length, 1);
    assert.match(threadUsers(page)[0].textContent, /Sent/);
    assert.equal(page.input.value, '');
    await page.send('And this');
    assert.equal(page.calls(appendV2).at(-1).closed_decision, undefined, 'the thread is open again');
    assert.equal(service.saved.length, 2);
  });
}

test('a finished send interrupted before its receipt is recovered once by its own ID', async t => {
  const service = lifecycleService();
  const page = await recordPanel(t, { ...service, reply(frame) {
    const saved = service.reply(frame);
    if (frame.type === appendV2) throw Error('Lost reply');
    return saved;
  } });
  await page.send('Continue here');
  const [sent] = page.calls(appendV2);
  assert.deepEqual(sent.closed_decision, reopens('rev'));
  await page.close();
  const next = await recordPanel(t, { ...service, store: page.store });
  assert.equal(next.calls(appendV2).length, 0);
  assert.equal(next.calls(lookupV2)[0].original_request_id, sent.request_id);
  assert.match(next.doc.body.textContent, /Sent/);
  assert.equal(service.saved.length, 1);
});

for (const [name, state, decision] of [['finished again', finished('rev-2'), reopens('rev-2')], ['open', openAgain(), undefined]]) {
  test(`a thread that is ${name} when a finished send arrives gets the same request once more`, async t => {
    const service = lifecycleService(); let raced = false;
    service.beforeAppend = () => { if (!raced) { raced = true; service.state = state; } };
    const page = await recordPanel(t, { ...service });
    await page.send('Continue here');
    for (let i = 0; i < 10 && page.calls(appendV2).length < 2; i++) await flush();
    const [first, second, ...rest] = page.calls(appendV2);
    assert.deepEqual(rest, []);
    assert.deepEqual(first.closed_decision, reopens('rev'));
    assert.equal(second.request_id, first.request_id);
    assert.equal(second.input, first.input);
    assert.deepEqual(second.closed_decision, decision);
    await flush();
    assert.equal(service.saved.length, 1);
    assert.equal((await page.box.records.list(threadId)).length, 1);
    assert.equal(threadUsers(page).length, 1);
    assert.match(threadUsers(page)[0].textContent, /Sent/);
    assert.equal(page.button('Resume'), undefined);
  });
}

test('a second refusal keeps the words with Resume and sends nothing more', async t => {
  const service = lifecycleService(); let change = 1;
  service.beforeAppend = () => { if (change < 3) service.state = finished('rev-' + ++change); };
  const page = await recordPanel(t, { ...service });
  await page.send('Keep these words');
  for (let i = 0; i < 10; i++) await flush();
  await page.refresh();
  const sent = page.calls(appendV2);
  assert.deepEqual(sent.map(frame => frame.closed_decision), [reopens('rev'), reopens('rev-2')]);
  assert.equal(new Set(sent.map(frame => frame.request_id)).size, 1);
  assert.equal(service.saved.length, 0);
  assert.match(page.doc.querySelector('.thread-recovery-card').textContent, /Keep these words/);
  page.button('Resume').click(); await flush();
  assert.equal(page.input.value, 'Keep these words');
  page.button('Send').click(); await flush();
  assert.equal(service.saved.length, 1);
  assert.equal(service.saved[0].request_id, sent[0].request_id);
  assert.deepEqual(service.saved[0].closed_decision, reopens('rev-3'));
});

for (const restart of [false, true]) {
  test(`a request is repeated once in its life${restart ? ', also after a restart' : ''}, and then each explicit Send is one append`, async t => {
    const service = lifecycleService(); let change = 1;
    service.beforeAppend = () => { service.state = finished('rev-' + ++change); };
    let page = await recordPanel(t, { ...service });
    await page.send('Keep these words');
    for (let i = 0; i < 8; i++) await flush();
    const sent = page.calls(appendV2);
    assert.equal(sent.length, 2);
    if (restart) { await page.close(); page = await recordPanel(t, { ...service, store: page.store }); }
    for (let sends = 1; sends <= 2; sends++) {
      const before = page.calls(appendV2).length;
      page.button('Resume').click(); await flush();
      page.button('Send').click();
      for (let i = 0; i < 8; i++) await flush();
      assert.equal(page.calls(appendV2).length, before + 1);
      assert.equal(page.calls(appendV2).at(-1).request_id, sent[0].request_id);
    }
    assert.equal(service.saved.length, 0);
    service.beforeAppend = () => {};
    page.button('Resume').click(); await flush();
    page.button('Send').click(); await flush();
    assert.deepEqual(service.saved.map(frame => frame.request_id), [sent[0].request_id]);
  });
}

test('a repeat that cannot be claimed keeps both the refused words and the newer draft', async t => {
  let refused = false, release;
  const store = storeFixture((next, data) => {
    for (const [key, value] of next) if (value?.state === 'unknown' && data.get(key)?.conflict) { refused = true; throw Error('Write refused'); }
  });
  const service = lifecycleService();
  service.beforeAppend = () => { service.state = finished('rev-2'); };
  const page = await recordPanel(t, { ...service, store, reply: frame => {
    if (frame.type !== appendV2 || release) return service.reply(frame);
    return new Promise((resolve, reject) => { release = () => { try { resolve(service.reply(frame)); } catch (error) { reject(error); } }; });
  } });
  await page.send('First words');
  page.input.value = 'Newer words'; page.input.dispatchEvent(new page.doc.defaultView.Event('input', { bubbles: true }));
  await flush();
  release();
  for (let i = 0; i < 8; i++) await flush();
  assert.equal(refused, true);
  assert.equal(page.calls(appendV2).length, 1);
  const [saved] = await page.box.records.list(threadId);
  assert.deepEqual([saved.state, saved.intent.input, await page.box.readDraft(threadId)], ['draft', 'First words', 'Newer words']);
});

test('a replay refused after a reconnect leaves the request unknown', async t => {
  let now = Date.now(); t.mock.method(Date, 'now', () => now);
  const service = lifecycleService();
  const first = await recordPanel(t, { ...service, reply(frame) {
    if (frame.type === appendV2) throw Error('Lost reply');
    return service.reply(frame);
  } });
  await first.send('Keep waiting');
  await first.close();
  service.beforeAppend = () => { service.state = finished('rev-2'); };
  const page = await recordPanel(t, { ...service, store: first.store });
  for (let i = 0; i < 4 && !page.calls(appendV2).length; i++) { now += 60_000; await page.refresh(); }
  assert.equal(page.calls(appendV2).length, 1);
  const [saved] = await page.box.records.list(threadId);
  assert.deepEqual([saved.state, saved.conflict, saved.intent.closed_decision], ['unknown', undefined, reopens('rev')]);
});

test('a finished send that was never saved comes back with Resume once the thread has changed', async t => {
  let now = Date.now(), lost = true; t.mock.method(Date, 'now', () => now);
  const service = lifecycleService();
  const page = await recordPanel(t, { ...service, reply(frame) {
    if (frame.type === appendV2 && lost) throw Error('Lost reply');
    return service.reply(frame);
  } });
  await page.send('Keep these words');
  const [sent] = page.calls(appendV2);
  service.state = finished('rev-2'); lost = false;
  for (let i = 0; i < 4 && !page.button('Resume'); i++) { now += 60_000; await page.refresh(); }
  const [row] = await page.box.records.list(threadId);
  assert.deepEqual([row.state, row.conflict, row.intent], ['draft', undefined, sent]);
  assert.match(page.doc.querySelector('.thread-recovery-card').textContent, /Keep these words/);
  for (let i = 0; i < 3; i++) { now += 60_000; await page.refresh(); }
  assert.equal(page.calls(appendV2).length, 1, 'nothing is submitted without Send');
  page.button('Resume').click(); await flush();
  assert.equal(page.input.value, 'Keep these words');
  page.button('Send').click();
  for (let i = 0; i < 10 && !service.saved.length; i++) await flush();
  assert.deepEqual(service.saved, [{ ...sent, closed_decision: reopens('rev-2') }]);
  assert.equal(page.calls(appendV2).length, 2);
});

for (const kind of ['photo', 'voice']) {
  test(`a ${kind} that was never saved in a changed finished thread keeps its media and ID through Resume`, async t => {
    let now = Date.now(); t.mock.method(Date, 'now', () => now);
    const store = storeFixture(), box = createThreadOutbox({ store, scope: 'a'.repeat(64), clientId: 'web-profile' });
    const intent = await box.records.persist({ thread_id: threadId, request_id: 'lost-' + kind, input: 'With media',
      ...(kind === 'photo' ? { attachments: [savedImage] } : { voice: { duration_s: 2 } }), closed_decision: reopens('rev') },
      await box.saveDraft(threadId, 'With media'));
    await box.records.start(intent);
    const service = lifecycleService(finished('rev-2'));
    const page = await recordPanel(t, { ...service, store });
    for (let i = 0; i < 4 && !page.button('Resume'); i++) { now += 60_000; await page.refresh(); }
    assert.equal(page.calls(appendV2).length, 0);
    page.button('Resume').click(); await flush();
    page.button('Send').click();
    for (let i = 0; i < 10 && !service.saved.length; i++) await flush();
    assert.deepEqual(service.saved, [{ ...intent, closed_decision: reopens('rev-2') }]);
  });
}

test('a message that lands between the lookup and the read of its thread ends as sent, never as a draft', async t => {
  let now = Date.now(), misses = 0, late; t.mock.method(Date, 'now', () => now);
  const service = lifecycleService();
  const page = await recordPanel(t, { ...service, show() {
    // The second miss is due for recovery. The read behind it is the first to see the message's own change.
    if (misses === 2 && !service.saved.length) { service.saved.push(late); service.state = { ...openAgain(), revision: 'rev-2' }; }
    return service.state;
  }, reply(frame) {
    if (frame.type === appendV2) { late = frame; throw Error('Lost reply'); }
    const answer = service.reply(frame);
    if (frame.type === lookupV2 && answer.state === 'unknown') misses++;
    return answer;
  } });
  await page.send('On its way');
  for (let i = 0; i < 4 && !service.saved.length; i++) { now += 60_000; await page.refresh(); }
  const [row] = await page.box.records.list(threadId);
  assert.deepEqual([service.saved.length, misses, row.state], [1, 2, 'saved']);
  assert.equal(page.button('Resume'), undefined);
  assert.equal(page.calls(appendV2).length, 1);
});

for (const [name, fail] of [
  ['fails', () => { throw Error('Lookup failed'); }],
  ['answers another request', () => ({ original_request_id: 'another', state: 'unknown' })],
  ['ends on another connection', (page, frame) => { page.connectionState.epoch++; return { original_request_id: frame.original_request_id, state: 'unknown' }; }]]) {
  test(`a second lookup that ${name} leaves a finished send as it is`, async t => {
    let now = Date.now(), lookups = 0, page; t.mock.method(Date, 'now', () => now);
    const service = lifecycleService();
    page = await recordPanel(t, { ...service, reply(frame) {
      if (frame.type === appendV2) throw Error('Lost reply');
      return frame.type === lookupV2 && ++lookups > 2 ? fail(page, frame) : service.reply(frame);
    } });
    await page.send('Still unclear');
    service.state = finished('rev-2');
    for (let i = 0; i < 4 && lookups < 3; i++) { now += 60_000; await page.refresh(); }
    assert.equal(lookups, 3);
    const [row] = await page.box.records.list(threadId);
    assert.deepEqual([row.state, row.intent.closed_decision], ['unknown', reopens('rev')]);
    assert.equal(page.button('Resume'), undefined);
    assert.equal(page.calls(appendV2).length, 1);
  });
}

test('words that come back unsaved keep the mark of their one repeat and never replace a newer claim', async () => {
  const box = createThreadOutbox({ store: storeFixture(), scope: 'a'.repeat(64), clientId: 'web-profile' });
  const first = await box.records.persist({ thread_id: threadId, request_id: 'repeated', input: 'Words',
    closed_decision: reopens('rev') }, await box.saveDraft(threadId, 'Words'));
  await box.records.start(first);
  await box.records.accept(first, { type: appendV2 + '.error', thread_id: threadId, request_id: first.request_id, refused: true, conflict: true });
  const second = await box.records.reclaim(first, reopens('rev-2'));
  assert.equal((await box.records.restoreUnsaved(first)).state, 'unknown');
  const row = await box.records.restoreUnsaved(second);
  assert.deepEqual([row.state, row.resubmitted, row.conflict], ['draft', true, undefined]);
  assert.deepEqual(await box.records.list(threadId), [row]);
});

test('a late refusal of the first copy leaves a finished send that went out again as it is', async t => {
  let now = Date.now(); const held = []; t.mock.method(Date, 'now', () => now);
  const service = lifecycleService();
  const page = await recordPanel(t, { ...service, reply: frame => frame.type !== appendV2 ? service.reply(frame)
    : new Promise((resolve, reject) => held.push(() => { try { resolve(service.reply(frame)); } catch (error) { reject(error); } })) });
  await page.send('Slow words');
  service.state = finished('rev-2');
  for (let i = 0; i < 4 && !page.button('Resume'); i++) { now += 60_000; await page.refresh(); }
  page.button('Resume').click(); await flush();
  page.button('Send').click();
  for (let i = 0; i < 10 && held.length < 2; i++) await flush();
  held[0]();
  for (let i = 0; i < 8; i++) await flush();
  let [row] = await page.box.records.list(threadId);
  assert.deepEqual([held.length, row.state, row.conflict, row.intent.closed_decision], [2, 'unknown', undefined, reopens('rev-2')]);
  held[1]();
  for (let i = 0; i < 8; i++) await flush();
  [row] = await page.box.records.list(threadId);
  assert.deepEqual([held.length, service.saved.length, row.state], [2, 1, 'saved']);
  assert.equal(page.button('Resume'), undefined);
});

test('a repeated finished send leaves a newer draft alone', async t => {
  const service = lifecycleService(); let raced = false, release;
  service.beforeAppend = () => { if (!raced) { raced = true; service.state = finished('rev-2'); } };
  const page = await recordPanel(t, { ...service, reply: frame => {
    if (frame.type !== appendV2 || release) return service.reply(frame);
    return new Promise((resolve, reject) => { release = () => { try { resolve(service.reply(frame)); } catch (error) { reject(error); } }; });
  } });
  await page.send('First words');
  page.input.value = 'Newer words'; page.input.dispatchEvent(new page.doc.defaultView.Event('input', { bubbles: true }));
  await flush();
  release();
  for (let i = 0; i < 10 && page.calls(appendV2).length < 2; i++) await flush();
  await flush();
  assert.deepEqual(page.calls(appendV2).map(frame => frame.input), ['First words', 'First words']);
  assert.equal(service.saved.length, 1);
  assert.equal(page.input.value, 'Newer words');
  assert.equal(await page.box.readDraft(threadId), 'Newer words');
});

for (const saved of [true, false]) {
  test(`voice interrupted after its changed decision ${saved ? 'was saved' : 'was lost'} recovers that same request`, async t => {
    const service = lifecycleService(); let appends = 0;
    service.beforeAppend = () => { if (!appends++) service.state = openAgain(); };
    const page = await recordPanel(t, { ...service, reply(frame) {
      if (frame.type === appendV2 && appends === 1) {
        if (saved) service.reply(frame);
        throw Error('App closed');
      }
      return service.reply(frame);
    } });
    const env = installVoiceCapture(page);
    page.input.dispatchEvent(new env.Event('input')); await flush();
    page.doc.querySelector('[data-next-mic]').click(); await flush();
    page.doc.querySelector('[data-next-voice-send]').click();
    for (let i = 0; i < 40 && page.calls(appendV2).length < 2; i++) await flush();
    await flush();
    const [first, second] = page.calls(appendV2);
    assert.deepEqual([first.closed_decision, second.closed_decision], [reopens('rev'), undefined]);
    const [stored] = await page.box.records.list(threadId);
    assert.deepEqual([stored.state, stored.intent.request_id, stored.intent.closed_decision], ['unknown', first.request_id, undefined]);
    await page.close();
    const next = await recordPanel(t, { ...service, store: page.store });
    for (let i = 0; i < 6; i++) await next.refresh();
    for (const frame of next.calls(appendV2)) assert.deepEqual(frame, second);
    assert.ok(service.saved.length <= 1);
    assert.match(next.doc.body.textContent, saved ? /Sent/ : /Spoken words/);
    if (saved) assert.equal(next.calls(appendV2).length, 0);
  });
}

for (const [name, choice] of [['new', { route: 'new' }], ['existing', { route: 'existing', destination_id: 'thr-' + '1'.repeat(32) }]]) {
  test(`Resume repeats a refused older ${name} choice and never moves it to this thread`, async t => {
    const store = storeFixture(), box = createThreadOutbox({ store, scope: 'a'.repeat(64), clientId: 'web-profile' });
    const intent = await box.records.persist({ thread_id: threadId, request_id: 'older-choice', input: 'Chosen elsewhere',
      closed_decision: { ...choice, expected_revision: 'old' } }, await box.saveDraft(threadId, 'Chosen elsewhere'));
    await box.records.start(intent);
    await box.records.accept(intent, { type: appendV2 + '.error', thread_id: threadId, request_id: intent.request_id, refused: true });
    const page = await recordPanel(t, { store, show: () => finished(), reply: frame => {
      if (frame.type === appendV2) throw { type: appendV2 + '.error', request_id: frame.request_id, error_code: 'thread_not_found' };
      return {};
    } });
    page.button('Resume').click(); await flush();
    page.button('Send').click(); await flush(); await flush();
    assert.deepEqual(page.calls(appendV2), [{ ...intent, closed_decision: { ...choice, expected_revision: 'rev' } }]);
    assert.match(page.doc.querySelector('.thread-recovery-card').textContent, /Chosen elsewhere/);
    page.button('Resume').click(); await flush();
    await page.send('Chosen elsewhere, edited');
    const edited = page.calls(appendV2).at(-1);
    assert.notEqual(edited.request_id, intent.request_id);
    assert.deepEqual(edited.closed_decision, reopens('rev'));
  });
}

test('a refusal other than a changed revision keeps the words without another append', async t => {
  const page = await recordPanel(t, { show: () => finished(), reply: frame => {
    if (frame.type === appendV2) throw { type: appendV2 + '.error', request_id: frame.request_id, error_code: 'thread_evolution_disabled' };
    return {};
  } });
  await page.send('Not available yet');
  for (let i = 0; i < 5; i++) await flush();
  assert.equal(page.calls(appendV2).length, 1);
  assert.match(page.doc.querySelector('.thread-recovery-card').textContent, /Not available yet/);
  assert.ok(page.button('Resume'));
});

for (const [name, before, after, decision] of [
  ['reopened elsewhere', finished(), openAgain(), undefined], ['finished elsewhere', openAgain(), finished('late'), reopens('late')]]) {
  test(`a thread ${name} before Send uses the state from its fresh read`, async t => {
    const service = lifecycleService(before);
    const page = await recordPanel(t, { ...service });
    service.state = after;
    await page.send('Current state');
    const [sent, ...rest] = page.calls(appendV2);
    assert.deepEqual(rest, []);
    assert.deepEqual(sent.closed_decision, decision);
    assert.equal(service.saved.length, 1);
  });
}

test('a finished send made offline waits for Retry with its exact request', async t => {
  const service = lifecycleService();
  const page = await recordPanel(t, { ...service });
  let online = false;
  Object.defineProperty(page.doc.defaultView.navigator, 'onLine', { get: () => online });
  await page.send('Written offline');
  assert.equal(page.calls(appendV2).length, 0);
  const [stored] = await page.box.records.list(threadId);
  assert.deepEqual([stored.state, stored.intent.closed_decision], ['not_submitted', reopens('rev')]);
  online = true;
  page.button('Retry').click(); await flush();
  assert.deepEqual(page.calls(appendV2), [stored.intent]);
  assert.equal(service.saved.length, 1);
});

test('Retry after the finished thread changed uses the fresh revision with the same ID', async t => {
  const service = lifecycleService();
  const page = await recordPanel(t, { ...service });
  let online = false;
  Object.defineProperty(page.doc.defaultView.navigator, 'onLine', { get: () => online });
  await page.send('Written offline');
  const [stored] = await page.box.records.list(threadId);
  service.state = finished('later'); online = true;
  page.button('Retry').click(); await flush();
  assert.deepEqual(page.calls(appendV2), [{ ...stored.intent, closed_decision: reopens('later') }]);
  assert.equal(service.saved.length, 1);
});

test('a refused draft resumed in a finished thread keeps its request ID', async t => {
  const page = await recordPanel(t, { reply(frame) {
    if (frame.type === appendV2) throw { type: appendV2 + '.error', request_id: frame.request_id,
      error_code: 'thread_transition_invalid' };
  } });
  await page.send('After closure');
  const [original] = page.calls(appendV2);
  await page.close();
  const service = lifecycleService();
  const resumed = await recordPanel(t, { ...service, store: page.store });
  resumed.button('Resume').click(); await flush();
  await resumed.close();
  const next = await recordPanel(t, { ...service, store: page.store });
  assert.equal(next.input.value, 'After closure');
  next.button('Send').click(); await flush();
  const [sent] = next.calls(appendV2);
  assert.equal(sent.request_id, original.request_id);
  assert.deepEqual(sent.closed_decision, reopens('rev'));
  assert.equal(service.saved.length, 1);
});

test('a merged finished thread refuses Send and keeps the words', async t => {
  const store = storeFixture(), scope = 'a'.repeat(64);
  const box = createThreadOutbox({ store, scope, clientId: 'web-profile' });
  await box.saveDraft(threadId, 'Too late here');
  // Even the target lookup returns the original ID. Never use that as authority.
  const other = 'thr-' + '1'.repeat(32);
  const page = await recordPanel(t, { store, show: () => ({ ...finished(), merged_into: other, canonical_thread_id: other }) });
  assert.equal(page.calls(appendV2).length, 0);
  assert.equal(page.doc.querySelector('[data-next-send]'), null);
  assert.equal(page.doc.querySelector('.threads-links button'), null);
  assert.equal(await box.readDraft(threadId), 'Too late here');
  assert.equal(await box.readDraft(other), null);
});

for (const state of ['not_submitted', 'unknown']) {
  test(`a saved ${state} request to another thread completes with its original destination`, async t => {
    const destination = 'thr-' + '1'.repeat(32), store = storeFixture();
    const box = createThreadOutbox({ store, scope: 'a'.repeat(64), clientId: 'web-profile' });
    const version = await box.saveDraft(threadId, 'Follow up');
    const intent = await box.records.persist({ thread_id: threadId, request_id: 'older-choice', input: 'Follow up',
      closed_decision: { route: 'existing', expected_revision: 'rev', destination_id: destination } }, version?.version ?? version);
    if (state === 'unknown') await box.records.start(intent);
    const page = await recordPanel(t, { store, show: () => finished(), reply: frame => frame.type === lookupV2
      ? { original_request_id: frame.original_request_id, state: 'saved', dispatch_id: 'r', destination_thread_id: destination }
      : { state: 'saved', dispatch_id: 'r', destination_thread_id: destination } });
    if (state === 'not_submitted') { page.button('Retry').click(); await flush(); }
    assert.deepEqual(page.calls(appendV2), state === 'not_submitted' ? [intent] : []);
    const [stored] = await page.box.records.list(threadId);
    assert.deepEqual([stored.state, stored.destinationThreadId], ['saved', destination]);
  });
}

test('the client carries no destination labels', () => {
  const fs = require('node:fs'), path = require('node:path'), root = path.join(__dirname, '..');
  const files = ['renderer/next', 'renderer/src', 'pentacle-chat-core/src', 'server'].flatMap(dir =>
    fs.readdirSync(path.join(root, dir), { recursive: true }).map(name => path.join(root, dir, name)))
    .filter(file => /\.(js|ts|html)$/.test(file) && !file.includes('node_modules'));
  assert.ok(files.length > 100);
  const labels = /Send destination|Choose a destination|Reopen this thread|Start a new thread|Post in another thread|'Post in '/;
  assert.deepEqual(files.filter(file => labels.test(fs.readFileSync(file, 'utf8'))).map(file => path.relative(root, file)), []);
});

test('a definitive closed refusal leaves an account-local draft without automatic submission', async t => {
  const first = await recordPanel(t, { reply(frame) {
    if (frame.type === appendV2) throw { type: appendV2 + '.error', request_id: frame.request_id,
      error_code: 'thread_transition_invalid', message: 'internal detail' };
  } });
  await first.send('keep this text');
  assert.match(first.doc.body.textContent, /Draft/);
  assert.match(first.doc.body.textContent, /keep this text/);
  assert.doesNotMatch(first.doc.body.textContent, /internal detail|Sending/);
  assert.equal(first.button('Retry'), undefined);
  await first.close();
  const closed = await recordPanel(t, { store: first.store, show: () => ({ ...wire.show, state: 'finished',
    pending_protocol: 'composite_v2' }) });
  assert.match(closed.doc.body.textContent, /keep this text/);
  assert.equal(closed.calls(lookupV2).length, 0);
  assert.equal(closed.calls(appendV2).length, 0);
  const send = closed.doc.querySelector('[data-next-send]');
  assert.equal(send.disabled, true);
  assert.equal(send.hidden, true);
});

test('legacy capability keeps the V1 fixture and a mid-send downgrade leaves the draft in place', async t => {
  const legacy = await recordPanel(t, { show: () => wire.show, reply: () => ({ state: 'admitted', dispatch_id: 'v1' }) });
  await legacy.send('existing protocol');
  const [frame] = legacy.calls('thread_ledger.thread.append.v1');
  assert.deepEqual(frame.expected_lead, wire.show.append_target);
  assert.equal(legacy.calls(pendingV2).length, 0);
  assert.equal(legacy.calls(appendV2).length, 0);
  let count = 0;
  const changed = await recordPanel(t, { show: () => ++count === 1 ? noLead : wire.show });
  await changed.send('do not downgrade');
  assert.equal(changed.input.value, 'do not downgrade');
  assert.equal(changed.calls('thread_ledger.thread.append.v1').length, 0);
  assert.equal(changed.calls(appendV2).length, 0);
});

test('a late save cannot reopen a dropped request or revert the next request', async t => {
  let release, stale = false;
  const page = await recordPanel(t, { reply(frame) {
    if (frame.type === appendV2) return frame.input === 'one'
      ? new Promise(resolve => { release = () => resolve({ state: 'saved', dispatch_id: 'first' }); })
      : { state: 'answered', dispatch_id: 'second' };
    if (frame.type === lookupV2) return { original_request_id: frame.original_request_id, state: 'dropped', dispatch_id: 'first' };
    if (frame.type === pendingV2 && stale) return { pending: [{ thread_id: threadId, state: 'saved', dispatch_id: 'first',
      request_id: page.calls(appendV2)[0].request_id }], next_key: null };
  } });
  await page.send('one'); await page.send('two');
  assert.deepEqual(page.calls(appendV2).map(f => f.input), ['one', 'two']);
  await page.refresh(); release(); await flush();
  stale = true; await page.refresh();
  assert.deepEqual((await page.box.records.list(threadId)).map(item => item.state), ['dropped', 'answered']);
  assert.match(page.doc.body.textContent, /Sent/);
  assert.doesNotMatch(page.doc.body.textContent, /Sending|Retry/);
  assert.ok(page.doc.querySelector('.next-working-time').parentNode.hidden);
});

test('rollback supports pending reads without enabling V2 writes and rejects a mismatched pending page', async t => {
  let phase = 'open';
  const page = await recordPanel(t, { show: () => ({ ...wire.show, pending_protocol: 'composite_v2' }),
    reply(frame) {
      if (frame.type !== pendingV2) return;
      if (phase === 'invalid') return { thread_id: 'wrong' };
      if (phase === 'done') return { pending: [], next_key: null };
      return { pending: [{ state: 'saved', request_id: 'other-device', dispatch_id: 'remote', thread_id: threadId }], next_key: null };
    } });
  assert.ok(page.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
  phase = 'invalid'; await page.refresh();
  assert.ok(page.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
  phase = 'done'; await page.refresh();
  assert.match(page.doc.body.textContent, /Sent/);
  assert.equal(page.doc.querySelector('.next-working-time').parentNode.hidden, true);
  assert.equal(page.calls(appendV2).length, 0);
});

test('a pending page proves a lost write was saved even if status is unavailable', async t => {
  let id;
  const page = await recordPanel(t, { reply(frame) {
    if (frame.type === appendV2) { id = frame.request_id; throw new Error('lost'); }
    if (frame.type === lookupV2) throw new Error('status unavailable');
    if (frame.type === pendingV2 && id) return { pending: [{ thread_id: threadId, request_id: id, dispatch_id: 'proof', state: 'saved' }] };
  } });
  await page.send('persisted');
  await page.refresh();
  assert.match(page.doc.body.textContent, /Sent/);
  assert.ok(page.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
  assert.doesNotMatch(page.doc.body.textContent, /Sending/);
  assert.equal((await page.box.records.list(threadId))[0].dispatchId, 'proof');
  assert.match(page.doc.querySelector('.thread-inner').textContent, /persisted/, 'the history read before pending confirmation is not coverage');
  await page.refresh();
  assert.doesNotMatch(page.doc.querySelector('.thread-inner').textContent, /persisted/, 'a later newest read retires the confirmed projection');
});

test('a scope change during handoff cannot apply a late V2 receipt to a new account', async t => {
  let finish;
  const page = await recordPanel(t, { reply(frame) {
    if (frame.type === appendV2) return new Promise(resolve => {
      finish = () => resolve({ state: 'saved', dispatch_id: 'late' });
    });
  } });
  await page.send('only in this account');
  page.connectionState.epoch++;
  finish(); await flush();
  assert.equal((await page.box.records.list(threadId))[0].state, 'unknown');
  const other = await recordPanel(t, { store: page.store, namespace: 'c'.repeat(64) });
  assert.deepEqual(await other.box.records.list(threadId), []);
  assert.doesNotMatch(other.doc.body.textContent, /only in this account/);
  assert.ok(other.doc.querySelector('.next-working-time').parentNode.hidden);
  assert.equal(other.calls(lookupV2).length, 0);
});

test('long pending reads resume from their cursor on the next refresh and keep IDs distinct', async t => {
  const page = await recordPanel(t, { reply(frame) {
    if (frame.type !== pendingV2) return;
    const key = frame.after_key || 0;
    if (key === 9) return { pending: [{ thread_id: threadId, request_id: 'old', dispatch_id: 'route', state: 'saved' }], next_key: null };
    return { pending: [], next_key: key + 1 };
  } });
  assert.equal(page.calls(pendingV2).length, 8);
  await page.refresh();
  const calls = page.calls(pendingV2);
  assert.deepEqual(calls.map(frame => frame.after_key), [undefined, 1, 2, 3, 4, 5, 6, 7, 8, 9]);
  assert.equal(new Set(calls.map(frame => frame.request_id)).size, 10);
  assert.ok(page.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
});

test('a fresh draft survives a missing acknowledgment and the original keeps its ID through rollback', async t => {
  let lose;
  const first = await recordPanel(t, { reply(frame) {
    if (frame.type === appendV2) return new Promise((_, reject) => { lose = () => reject(new Error('lost')); });
  } });
  await first.send('original');
  first.input.value = 'different draft';
  first.input.dispatchEvent(new first.doc.defaultView.Event('input', { bubbles: true }));
  await flush(); lose(); await flush();
  const [original] = first.calls(appendV2);
  assert.equal(first.input.value, 'different draft');
  await first.close();
  const resumed = await recordPanel(t, { store: first.store, show: () => ({ ...wire.show, pending_protocol: 'composite_v2' }),
    reply: frame => frame.type === lookupV2 ? { original_request_id: original.request_id, state: 'saved', dispatch_id: 'recovered' } : {} });
  assert.equal(resumed.input.value, 'different draft');
  assert.equal(resumed.calls(lookupV2)[0].original_request_id, original.request_id);
  assert.equal(resumed.calls('thread_ledger.thread.append.v1').length, 0);
  assert.match(resumed.doc.body.textContent, /Sent/);
  assert.ok(resumed.doc.querySelector('.next-working:not([hidden]) .next-working-time'));
  assert.equal(resumed.button('Retry'), undefined);
});

const blankList = { ...wire.list, threads: [], start_protocol: 'composite_v2' };
async function openFirstMessage(t, options) {
  const panel = await recordPanel(t, { select: false, list: blankList, ...options });
  panel.button('New thread').click();
  await flush();
  const box = panel.doc.querySelector('[aria-label="First message"]');
  const edit = async text => {
    box.value = text;
    box.dispatchEvent(new panel.doc.defaultView.Event('input'));
    await flush();
  };
  return { ...panel, edit, box };
}

test('offline public opening keeps its own ID and sends once only on explicit Retry', async t => {
  let before;
  const store = storeFixture(async rows => {
    const current = [...rows.values()].find(r => r?.pending?.state === 'failed');
    if (current) before = current.pending;
  });
  const page = await openFirstMessage(t, { store });
  Object.defineProperty(page.doc.defaultView.navigator, 'onLine', { value: false });
  const original = '  Not submitted\nexact ';
  await page.edit(original);
  page.button('Send').click(); await flush();
  assert.equal(page.calls(startV2).length, 0);
  assert.ok(before?.request_id);
  assert.equal(before.input, original);
  await page.close();
  const other = await recordPanel(t, { store, select: false, list: blankList, namespace: 'b'.repeat(64) });
  assert.equal(other.button('Retry'), undefined);
  assert.equal(other.calls(startStatus).length, 0);
  assert.doesNotMatch(other.doc.body.textContent, /Not submitted/);
  await other.close();
  const again = await recordPanel(t, { store, select: false, list: blankList,
    reply: () => ({ state: 'saved', dispatch_id: 'route' }) });
  assert.equal(again.calls(startV2).length + again.calls(startStatus).length, 0);
  const retry = again.button('Retry');
  retry.click(); retry.click(); await flush();
  assert.deepEqual(again.calls(startV2), [{ type: startV2, request_id: before.request_id, input: original }]);
});

test('definitive refusal during a first send keeps both drafts without a retry or lookup', async t => {
  let reject;
  const page = await openFirstMessage(t, { reply: () => new Promise((_, no) => { reject = no; }) });
  await page.edit('First text');
  page.button('Send').click(); await flush();
  const [first] = page.calls(startV2);
  await page.edit('Newer text');
  reject({ type: startV2 + '.error', request_id: first.request_id,
    error_code: 'thread_append_v2_disabled', message: 'internal detail' });
  await flush();
  await page.close();
  const restored = await recordPanel(t, { store: page.store, select: false, list: blankList });
  assert.equal(restored.calls(startStatus).length + restored.calls(startV2).length, 0);
  assert.equal(restored.doc.querySelector('[aria-label="First message"]').value, 'Newer text');
  assert.match(restored.doc.body.textContent, /First text/);
  assert.doesNotMatch(restored.doc.body.textContent, /internal detail|Sending/);
  assert.equal(restored.button('Retry'), undefined);
  assert.equal(restored.button('Resume').disabled, true);
  const box = restored.doc.querySelector('[aria-label="First message"]');
  box.value = ''; box.dispatchEvent(new restored.doc.defaultView.Event('input')); await flush();
  restored.button('Resume').click(); await flush();
  assert.equal(box.value, 'First text');
  assert.equal(restored.calls(startV2).length, 0);
});

test('missing first message reuses its original opening on the blank composer', async t => {
  let now = Date.now(), attempts = 0;
  t.mock.method(Date, 'now', () => now);
  const page = await openFirstMessage(t, { reply(frame) {
    if (frame.type === startStatus) return { thread_id: undefined, state: 'unknown', original_request_id: frame.original_request_id };
    if (++attempts === 1) throw new Error('lost');
    return {state: 'saved', dispatch_id: 'one'};
  } });
  await page.edit('A single opening');
  page.button('Send').click(); await flush();
  const [original] = page.calls(startV2);
  now += 5000; await page.refresh();
  now += 5000; await page.refresh();
  assert.deepEqual(page.calls(startV2), [original, original]);
  assert.ok(page.button('New thread'));
});

test('unknown first-send status and a switched account never mint a replacement operation', async t => {
  const page = await openFirstMessage(t, { reply: async () => { throw new Error('late'); } });
  await page.edit('Account A private draft');
  page.button('Send').click(); await flush();
  const [first] = page.calls(startV2);
  await page.close();
  const second = await recordPanel(t, { store: page.store, namespace: 'b'.repeat(64), select: false, list: blankList });
  assert.equal(second.calls(startStatus).length + second.calls(startV2).length, 0);
  assert.doesNotMatch(second.doc.body.textContent, /Account A/);
  await second.close();
  const back = await recordPanel(t, { store: page.store, select: false, list: blankList,
    reply: frame => ({ thread_id: undefined, state: 'unknown', original_request_id: frame.original_request_id }) });
  back.button('Check status').click(); await flush();
  assert.equal(back.calls(startV2).length, 0);
  assert.equal(back.button('Retry'), undefined);
  const reads = back.calls(startStatus);
  assert.equal(reads.length, 2);
  assert.ok(reads.every(r => r.original_request_id === first.request_id && r.request_id !== first.request_id));
  assert.notEqual(reads[0].request_id, reads[1].request_id);
});

test('a linked thread uses the same blank composer and leaves the source draft intact', async t => {
  const list = {...wire.list, start_protocol: 'composite_v2'};
  const page = await recordPanel(t, { list, reply: () => ({ state: 'saved', dispatch_id: 'linked' }) });
  page.input.value = 'Keep this draft';
  page.input.dispatchEvent(new page.doc.defaultView.Event('input'));
  await flush();
  const link = page.doc.querySelector('.card-head button[aria-label="New linked thread"]');
  assert.ok(link?.querySelector('svg'));
  assert.equal(link.title, 'New linked thread');
  assert.doesNotMatch(page.doc.querySelector('.card-head').textContent, /New (linked )?thread/i);
  link.click(); await flush();
  const opening = page.doc.querySelector('[aria-label="First message"]');
  assert.equal(opening.value, '');
  assert.ok(page.button('Remove link'));
  opening.value = 'Separate question';
  opening.dispatchEvent(new page.doc.defaultView.Event('input'));
  await flush();
  page.button('Send').click(); await flush();
  const [sent] = page.calls(startV2);
  assert.equal(sent.linked_from, threadId);
  assert.equal(sent.input, 'Separate question');
  assert.equal(page.calls(appendV2).length, 0);
  assert.equal(await page.box.readDraft(threadId), 'Keep this draft');
  assert.equal(page.button('Remove link'), undefined);
});

test('source navigation is offered only for an accessible link in the current detail', async t => {
  const id = 'thr-' + 'c'.repeat(32);
  const older = {...wire.list.threads[0], thread_id: id, canonical_thread_id: id, title: 'Origin'};
  const list = {...wire.list, threads: [...wire.list.threads, older]};
  const page = await recordPanel(t, { list, show: frame => frame.thread_id === id ?
    {...noLead, ...older} : {...noLead, linked_from: id} });
  page.button('Open source').click(); await flush();
  assert.equal(page.calls('thread_ledger.thread.show').at(-1).thread_id, id);
  assert.equal(page.button('Open source'), undefined);
  const hidden = await recordPanel(t, { show: () => ({...noLead, linked_from: id}) });
  assert.equal(hidden.button('Open source'), undefined);
});

test('an explicit first send opens the returned conversation from the refreshed list', async t => {
  const page = await recordPanel(t, { select: false, list: { ...wire.list, start_protocol: 'composite_v2' },
    reply: () => ({ state: 'saved', dispatch_id: 'new-thread' }) });
  page.button('New thread').click();
  const input = page.doc.querySelector('[aria-label="First message"]');
  input.value = 'Please start here';
  input.dispatchEvent(new page.doc.defaultView.Event('input'));
  await flush();
  page.button('Send').click(); await flush();
  assert.equal(page.calls(startV2).length, 1);
  assert.equal(page.calls(appendV2).length, 0);
  assert.equal(page.doc.querySelector('.next-chat-title span')?.textContent, wire.show.title);
  assert.ok(page.doc.querySelector('.threads-detail [data-next-message]'));
});

const withMedia = () => ({ ...noLead, media_protocol: 'thread_media_v1' });
test('a mounted V2 thread offers the same image picker and microphone as Chat', async t => {
  const page = await recordPanel(t, { show: withMedia });
  for (const selector of ['[data-next-attach]', '[data-next-mic]']) {
    assert.equal(page.doc.querySelector(selector).hidden, false, selector);
  }
  assert.equal(page.calls(appendV2).length, 0);
});

const uploaded = { ok: true, blob_sha: 'a'.repeat(64) };
const savedMedia = () => ({ state: 'saved', dispatch_id: 'saved-media' });
const mediaList = { ...blankList, media_protocol: 'thread_media_v1' };
async function pickPhoto(page) {
  const env = page.doc.defaultView;
  env.URL.createObjectURL = () => 'blob:local-only';
  env.Image = class {
    naturalWidth = 12; naturalHeight = 10;
    set src(_) { queueMicrotask(() => this.onload()); }
  };
  const picker = page.doc.querySelector('[data-next-file-input]');
  const photo = new env.File(['test'], 'picture.png', {type: 'image/png'});
  Object.defineProperty(picker, 'files', {value: [photo], configurable: true});
  picker.dispatchEvent(new env.Event('change'));
  for (let i = 0; i < 30 && !page.doc.querySelector('[data-attachment-id]'); i++) await flush();
  assert.ok(page.doc.querySelector('[data-attachment-id]'));
}
const savedImage = {key: uploaded.blob_sha, mime: 'image/png', width: 12, height: 10, bytes: 4};
test('a photo-only send is scoped to the selected thread and stored without local preview data', async t => {
  const page = await recordPanel(t, { show: withMedia, reply: savedMedia, media: {chatUploadBlob: async () => uploaded} });
  await pickPhoto(page);
  page.button('Send').click(); await flush();
  const [frame] = page.calls(appendV2);
  assert.equal(frame?.thread_id, threadId);
  assert.equal(frame.input, '');
  assert.deepEqual(frame.attachments, [savedImage]);
  const [saved] = await page.box.records.list(threadId);
  assert.equal(saved.intent.request_id, frame.request_id);
  assert.deepEqual(saved.intent.attachments, [savedImage]);
  assert.equal(page.doc.querySelector('[data-attachment-id]'), null);
});

test('opening offline saves the image in the original request and retries without uploading again', async t => {
  const page = await openFirstMessage(t, {list: mediaList, media: {chatUploadBlob: async () => uploaded}});
  Object.defineProperty(page.doc.defaultView.navigator, 'onLine', {value: false});
  await pickPhoto(page);
  page.button('Send').click(); await flush();
  assert.equal(page.calls(startV2).length, 0);
  await page.close();
  const restored = await recordPanel(t, {store: page.store, list: mediaList, select: false, reply: savedMedia});
  restored.button('Retry').click(); await flush();
  const [frame] = restored.calls(startV2);
  assert.deepEqual(frame?.attachments, [savedImage]);
  assert.equal(frame.input, '');
});

test('media withdrawal at fresh show never sends the caption alone or loses the draft', async t => {
  let available = true;
  const page = await recordPanel(t, {show: () => available ? withMedia() : noLead,
    media: {chatUploadBlob: async () => uploaded}});
  await pickPhoto(page); available = false;
  await page.send('Caption');
  assert.equal(page.calls(appendV2).length, 0);
  assert.equal(page.input.value, 'Caption');
  assert.ok(page.doc.querySelector('[data-attachment-id]'));
  assert.match(page.doc.body.textContent, /unavailable|could not save/i);
});

function installVoiceCapture(page, onCapture = () => {}) {
  const env = page.doc.defaultView;
  Object.defineProperty(page.doc, 'hidden', { configurable: true, value: false });
  env.isSecureContext = true;
  env.navigator.mediaDevices = {getUserMedia: async constraints => { onCapture(constraints); return {getTracks: () => []}; }};
  env.AudioContext = class {
    async resume() {} async close() {}
    createMediaStreamSource() { return {connect() {}, disconnect() {}}; }
    createAnalyser() { return {getFloatTimeDomainData() {}, disconnect() {}}; }
  };
  env.MediaRecorder = class {
    static isTypeSupported() { return true; }
    start() {}
    stop() { this.ondataavailable({data: new Blob(['audio'])}); this.onstop(); }
  };
  return env;
}

test('voice is transcribed into a single saved thread request and leaves subsequent typing alone', async t => {
  let finish, completeAppend;
  const page = await recordPanel(t, { show: withMedia, reply: frame => frame.type === appendV2
    ? new Promise(resolve => { completeAppend = resolve; }) : savedMedia(), media: {
    chatUploadBlob: async () => uploaded,
    chatTranscribeBlob: () => new Promise(resolve => { finish = resolve; }),
  }});
  const env = installVoiceCapture(page);
  page.input.dispatchEvent(new env.Event('input')); await flush();
  page.doc.querySelector('[data-next-mic]').click(); await flush();
  page.doc.querySelector('[data-next-voice-send]').click(); await flush();
  assert.equal(typeof finish, 'function', page.doc.body.textContent);
  const voicePending = page.doc.querySelector('.threads-history [data-next-voice-pending]');
  assert.ok(voicePending, 'A scoped thread voice recording must appear in the conversation like ordinary Chat');
  assert.equal(voicePending.querySelector('[data-next-voice-status]').textContent, 'Sending');
  assert.match(voicePending.querySelector('[data-next-voice-duration]').textContent, /^0:\d{2}$/);
  page.input.value = 'Keep this'; page.input.dispatchEvent(new env.Event('input'));
  finish({ ok: true, text: 'Spoken words' }); await flush();
  assert.equal(typeof completeAppend, 'function');
  assert.equal(page.doc.querySelector('[data-next-voice-pending]'), null, 'The saved optimistic row replaces voice preparation feedback');
  const voiceRows = [...page.doc.querySelectorAll('.threads-history .slot-chat-row.is-user')].filter(row => row.textContent.includes('Spoken words'));
  assert.equal(voiceRows.length, 1);
  assert.match(voiceRows[0].querySelector('.slot-chat-voice-caption').textContent, /^0:\d{2}$/);
  assert.match(voiceRows[0].textContent, /Sending/i);
  const calls = page.calls(appendV2);
  assert.equal(calls.length, 1, page.doc.body.textContent);
  assert.equal(calls[0].input, 'Spoken words');
  assert.ok(calls[0].voice.duration_s >= 1);
  assert.equal(page.input.value, 'Keep this');
  await page.close();
  let echoed = false;
  const restored = await recordPanel(t, { store: page.store, show: withMedia,
    reply: frame => frame.type === lookupV2 ? { original_request_id: calls[0].request_id, state: 'unknown' } : {},
    timeline: () => echoed ? timelinePage([{ ...wire.timeline.entries[1], subject_id: calls[0].request_id,
      request_id: calls[0].request_id, text: calls[0].input, voice: calls[0].voice }]) : wire.timeline });
  const restoredRows = () => [...restored.doc.querySelectorAll('.threads-history .slot-chat-row.is-user')].filter(row => row.textContent.includes('Spoken words'));
  assert.equal(restoredRows().length, 1);
  assert.match(restoredRows()[0].textContent, /Sending/i);
  assert.ok(restoredRows()[0].querySelector('.slot-chat-voice-caption'));
  assert.equal(restored.input.value, 'Keep this');
  completeAppend(savedMedia()); await flush();
  echoed = true; await restored.refresh();
  assert.equal(restoredRows().length, 1);
  assert.ok(restoredRows()[0].querySelector('.slot-chat-voice-caption'));
  assert.equal(restored.calls(appendV2).length, 0);
});

test('scoped thread voice upload retry stays in the conversation and produces one transcript', async t => {
  let uploads = 0, transcriptions = 0, sent;
  const page = await recordPanel(t, { show: withMedia, reply: frame => { if (frame.type === appendV2) sent = frame; return savedMedia(); },
    timeline: () => sent ? timelinePage([voiceOrderEcho(sent, '2026-12-23T00:38:00Z')]) : wire.timeline, media: {
    chatUploadBlob: async () => ++uploads === 1 ? { ok: false } : uploaded,
    chatTranscribeBlob: async () => { transcriptions++; return { ok: true, text: 'Retried voice' }; },
  }});
  const env = installVoiceCapture(page);
  page.input.dispatchEvent(new env.Event('input')); await flush();
  page.doc.querySelector('[data-next-mic]').click(); await flush();
  page.doc.querySelector('[data-next-voice-send]').click(); await flush();
  const pending = page.doc.querySelector('.threads-history [data-next-voice-pending]');
  assert.equal(pending.querySelector('[data-next-voice-status]').textContent, 'Failed to send');
  assert.equal(page.calls(appendV2).length, 0);
  pending.querySelector('[data-next-voice-retry]').click(); await flush();
  assert.equal(uploads, 2);
  assert.equal(transcriptions, 1);
  assert.equal(page.calls(appendV2).length, 1);
  assert.equal(page.doc.querySelector('[data-next-voice-pending]'), null);
  const rows = [...page.doc.querySelectorAll('.threads-history .slot-chat-row.is-user')].filter(row => row.textContent.includes('Retried voice'));
  assert.equal(rows.length, 1);
  assert.ok(rows[0].querySelector('.slot-chat-voice-caption'));
});

test('a stale connection cannot upload the selected image using a replacement account', async t => {
  let uploads = 0;
  const page = await recordPanel(t, { show: withMedia, media: {
    chatUploadBlob: async () => { uploads++; return uploaded; },
  }});
  await pickPhoto(page);
  page.connectionState.epoch++;
  page.button('Send').click(); await flush();
  assert.equal(uploads, 0);
  assert.equal(page.calls(appendV2).length, 0);
});

test('removing an image during upload cannot send the changed draft or the old photo', async t => {
  let finish;
  const page = await recordPanel(t, { show: withMedia, media: {
    chatUploadBlob: () => new Promise(resolve => { finish = resolve; }),
  }});
  await pickPhoto(page);
  await page.send('Caption');
  assert.equal(page.doc.querySelector('[data-next-upload]').textContent, 'Uploading');
  page.doc.querySelector('[data-next-remove-attachment]').click();
  finish(uploaded); await flush();
  assert.equal(page.calls(appendV2).length, 0);
  assert.equal(page.input.value, 'Caption');
  assert.match(page.doc.body.textContent, /Draft changed/);
});

test('linked first send keeps the original source and image across a lost reply', async t => {
  let now = Date.now();
  t.mock.method(Date, 'now', () => now);
  const list = { ...mediaList, threads: wire.list.threads };
  const page = await recordPanel(t, {list, show: withMedia,
    media: {chatUploadBlob: async () => uploaded},
    reply: frame => {
      if (frame.type === startV2) throw new Error('Lost response');
      if (frame.type === startStatus) return {thread_id: undefined, state: 'unknown', original_request_id: frame.original_request_id};
    }});
  page.doc.querySelector('button[aria-label="New linked thread"]').click(); await flush();
  await pickPhoto(page); page.button('Send').click(); await flush();
  const [original] = page.calls(startV2);
  assert.equal(original.linked_from, threadId);
  assert.deepEqual(original.attachments, [savedImage]);
  for (let i = 0; i < 3 && page.calls(startV2).length < 2; i++) {
    now += 30000; page.button('Check status').click(); await flush();
  }
  assert.deepEqual(page.calls(startV2), [original, original]);
});

function pickDeferredPhoto(page, count = 1) {
  const env = page.doc.defaultView;
  const complete = [];
  env.URL.createObjectURL = () => 'blob:proof-fixture';
  env.URL.revokeObjectURL = () => {};
  env.Image = class {
    naturalWidth = 12;
    naturalHeight = 10;
    set src(_) { complete.push(() => this.onload()); }
  };
  const picker = page.doc.querySelector('[data-next-file-input]');
  Object.defineProperty(picker, 'files', {value: Array.from({length: count}, (_, i) => new env.File([String(i)], `photo-${i}.png`, {type: 'image/png'})), configurable: true});
  picker.dispatchEvent(new env.Event('change'));
  return complete;
}

for (const mode of ['current', 'first']) {
  test(`${mode} Send must await the selected photo decode`, async t => {
    const data = { show: withMedia, list: mode === 'first' ? mediaList : wire.list, reply: savedMedia,
      media: { chatUploadBlob: async () => uploaded } };
    const page = await (mode === 'first' ? openFirstMessage(t, data) : recordPanel(t, data));
    const input = mode === 'first' ? page.box : page.input;
    const action = mode === 'first' ? startV2 : appendV2;
    const env = page.doc.defaultView;
    input.value = 'Photo caption';
    input.dispatchEvent(new env.Event('input'));
    await flush();
    const complete = pickDeferredPhoto(page);
    assert.equal(complete.length, 1);
    page.button('Send').click();
    input.dispatchEvent(new env.KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
    await flush();
    const whileDecoding = page.calls(action).map(frame => ({input: frame.input, attachments: frame.attachments?.length ?? 0}));
    complete.shift()();
    for (let i = 0; i < 25; i++) await flush();
    assert.deepEqual(whileDecoding, [], 'Send during decode must never dispatch a caption without the selected image');
  });
}

for (const mode of ['current', 'first']) {
  test(`${mode} reopened and edited recovered draft keeps its other photo`, async t => {
    let firstAttempt = true, uploads = 0;
    const action = mode === 'first' ? startV2 : appendV2;
    const data = { show: withMedia, list: mode === 'first' ? mediaList : wire.list,
      media: { chatUploadBlob: async () => ({...uploaded, blob_sha: (++uploads % 2 ? 'a' : 'b').repeat(64)}) },
      reply: frame => {
        if (frame.type === action && firstAttempt) {
          firstAttempt = false;
          throw {type: action + '.error', request_id: frame.request_id, error_code: 'attachment_missing'};
        }
        return savedMedia();
      } };
    const page = await (mode === 'first' ? openFirstMessage(t, data) : recordPanel(t, data));
    const input = mode === 'first' ? page.box : page.input;
    input.value = 'Original caption';
    input.dispatchEvent(new page.doc.defaultView.Event('input'));
    const complete = pickDeferredPhoto(page, 2);
    assert.equal(complete.length, 2);
    while (complete.length) {
      complete.shift()();
      for (let j = 0; j < 25; j++) await flush();
    }
    assert.equal(page.doc.querySelectorAll('[data-next-remove-attachment]').length, 2);
    page.button('Send').click(); await flush();
    const original = page.calls(action)[0];
    assert.equal(original.attachments.length, 2);
    page.button('Resume').click(); await flush();
    assert.equal(page.doc.querySelectorAll('[data-next-remove-attachment]').length, 2);
    page.doc.querySelector('[data-next-remove-attachment]').click(); await flush();
    assert.equal(page.doc.querySelectorAll('[data-next-remove-attachment]').length, 1);
    await page.close();
    const reopened = await recordPanel(t, {...data, store: page.store, select: mode === 'current'});
    reopened.button('Send').click(); await flush();
    const newAttempt = reopened.calls(action)[0];
    assert.equal(newAttempt?.input, 'Original caption');
    assert.equal(newAttempt?.attachments?.length, 1);
    assert.notEqual(newAttempt?.request_id, original.request_id);
    assert.equal(newAttempt?.attachments?.[0]?.key, original.attachments[1].key, 'Reopening must retain the remaining photo and never dispatch only the caption');
  });
}

for (const mode of ['current', 'first']) {
  test(`${mode} unavailable blob store gives a correlated refusal`, async t => {
    const action = mode === 'first' ? startV2 : appendV2;
    const data = { show: withMedia, list: mode === 'first' ? mediaList : wire.list,
      media: { chatUploadBlob: async () => uploaded },
      reply: frame => {
        if (frame.type === action) throw {type: action + '.error', request_id: frame.request_id,
          ...(mode === 'current' && {thread_id: threadId}), error_code: 'attachment_fetch_failed'};
      } };
    const page = await (mode === 'first' ? openFirstMessage(t, data) : recordPanel(t, data));
    await pickPhoto(page);
    page.button('Send').click(); await flush();
    const frame = page.calls(action)[0];
    assert.equal(frame.attachments.length, 1);
    const refusal = !!page.button('Resume');
    assert.equal(page.calls(action).length, 1);
    assert.equal(refusal, true, 'A definitive media validation error must let the user resume the preserved draft');
  });
}

for (const opening of [false, true]) {
  for (const reopen of [false, true]) {
    test(`${opening ? 'first' : 'current'} photo replay refusal preserves the original receipt ${reopen ? 'after reopen' : 'in place'}`, async t => {
      let now = Date.now(), writes = 0, visible = false;
      t.mock.method(Date, 'now', () => now);
      const action = opening ? startV2 : appendV2;
      const status = opening ? startStatus : lookupV2;
      const data = {
        show: withMedia, list: opening ? {...mediaList} : wire.list,
        media: { chatUploadBlob: async () => uploaded },
        reply(frame) {
          if (frame.type === status) return { original_request_id: frame.original_request_id,
            ...(visible ? { state: 'saved', dispatch_id: 'original-saved' }
              : { state: 'unknown', ...(opening && { thread_id: undefined }) }) };
          if (frame.type !== action) return;
          if (++writes === 1) throw new Error('Lost response');
          throw { type: action + '.error', request_id: frame.request_id, error_code: 'attachment_fetch_failed',
            ...(!opening && { thread_id: threadId }) };
        }
      };
      let page = await (opening ? openFirstMessage(t, data) : recordPanel(t, data));
      const check = async () => {
        if (!opening) return page.refresh();
        page.button('Check status')?.click(); await flush();
      };
      await pickPhoto(page);
      page.button('Send').click(); await flush();
      const [sent] = page.calls(action);
      assert.equal(sent.attachments.length, 1);
      await check();
      now += 5000;
      await check();
      assert.deepEqual(page.calls(action), [sent, sent]);
      if (reopen) {
        await page.close();
        page = await recordPanel(t, { ...data, store: page.store, select: !opening });
      }
      const before = page.calls(status).length;
      visible = true;
      if (opening) data.list.threads = wire.list.threads;
      await check();
      assert.equal(page.button('Resume'), undefined);
      assert.equal(page.button('Retry'), undefined);
      assert.deepEqual(page.calls(status).slice(before).map(f => f.original_request_id), [sent.request_id]);
      if (opening) {
        assert.equal(page.button('Check status'), undefined);
        assert.equal(page.doc.querySelector('.next-chat-title span')?.textContent, wire.show.title);
        assert.equal(page.calls(appendV2).length, 0);
      } else {
        const rows = await page.box.records.list(threadId);
        assert.deepEqual(rows.map(r => [r.intent.request_id, r.state, r.dispatchId]),
          [[sent.request_id, 'saved', 'original-saved']]);
      }
      assert.equal(writes, 2);
    });
  }
}

for (const state of ['finished', 'parked', 'open']) {
  test('direct link loads ' + state + ' by ID without adding it to browsing', async t => {
    const dom = new JSDOM('<div id="host"></div>'), namespace = 'a'.repeat(64), calls = [];
    const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
    const id = wire.show.thread_id;
    const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
      async threadList(scope, view) { calls.push(['list', view]); return { ...wire.list, view, threads: [] }; },
      async threadShow(scope, key) { calls.push(['show', key]); return { ...wire.show, state }; },
      async threadTimeline(scope, key) { calls.push(['timeline', key]); return wire.timeline; } };
    const panel = await mountThreadPanel(dom.window.document.querySelector('#host'), { cc, boundary, env: dom.window,
      initialThreadId: id, openStore: async () => storeFixture() });
    t.after(() => { panel.destroy(); dom.window.close(); });
    await flush(); await flush();
    assert.deepEqual(calls, [['list', 'open_attention'], ['show', id], ['timeline', id]]);
    assert.ok(dom.window.document.querySelector('.threads-detail'));
    assert.match(dom.window.document.body.textContent, /Existing/);
  });
}

test('Recent rechecks visible activity on entry and while open, retiring a late list when reading', async t => {
  const dom = new JSDOM('<div id="host"></div>', { pretendToBeVisual: true });
  const { document } = dom.window, scope = { namespace: 'a'.repeat(64), connectionGeneration: '1' };
  const boundary = createThreadShellBoundary({ readScope: async () => scope });
  const timers = new Map();
  const env = Object.create(dom.window);
  env.setTimeout = (fn, ms) => { timers.set(fn, ms); return fn; };
  env.clearTimeout = fn => timers.delete(fn);
  const row = wire.list.threads[0], other = 'thr-' + '1'.repeat(32), waiting = 'thr-' + '2'.repeat(32);
  let reads = 0, release;
  const cc = {
    async threadScopeGet() { return scope; },
    async threadShow() { return wire.show; },
    async threadTimeline() { return wire.timeline; },
    async threadList(ns, view) {
      assert.equal(ns, scope.namespace);
      assert.equal(view, 'open_attention');
      reads++;
      if (reads === 4) return new Promise(resolve => { release = resolve; });
      return { ...wire.list, view, start_protocol: 'composite_v2', threads: [
        { ...row, thread_id: waiting, canonical_thread_id: waiting, title: 'Waiting',
          waiting: true, last_visible_at: '2026-12-22T09:00:00Z' },
        { ...row, last_visible_at: '2026-12-22T11:28:00Z' },
        { ...row, thread_id: other, canonical_thread_id: other, title: 'Native',
          last_visible_at: reads === 2 ? '2026-12-22T18:29:00Z' : '2026-12-22T10:43:00Z' },
      ] };
    },
  };
  const store = storeFixture();
  await store.transact(tx => tx.put(JSON.stringify(['public-opening-v2', scope.namespace]), { draft: 'First draft' }));
  const panel = await mountThreadPanel(document.querySelector('#host'), { cc, boundary, env,
    openStore: async () => store });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  const titles = () => Array.from(document.querySelectorAll('.threads-row strong'), node => node.textContent);
  const tick = async () => {
    assert.equal(timers.size, 1);
    const [fn] = timers.keys(); timers.delete(fn); void fn(); await flush();
  };
  assert.equal(timers.size, 1);
  assert.deepEqual(titles(), ['Waiting', 'Existing', 'Native']);
  await tick();
  assert.deepEqual(titles(), ['Waiting', 'Native', 'Existing']);
  Object.defineProperty(document, 'hidden', { configurable: true, value: true });
  await tick();
  assert.equal(reads, 2);
  delete document.hidden;
  const first = document.querySelector('[aria-label="First message"]');
  first.focus();
  first.setSelectionRange(2, 5);
  await tick();
  assert.deepEqual(titles(), ['Waiting', 'Existing', 'Native']);
  assert.equal(document.activeElement, first);
  assert.equal(first.value, 'First draft');
  assert.deepEqual([first.selectionStart, first.selectionEnd], [2, 5]);
  document.querySelector('.threads-tabs button:last-child').click();
  assert.equal(timers.size, 1);
  document.querySelector('.threads-tabs button:first-child').click();
  assert.equal(timers.size, 1);
  await tick();
  document.querySelector('[aria-label="Open Existing"]').click();
  await flush(); await flush();
  const input = document.querySelector('[data-next-message]');
  input.value = 'still here';
  release({ ...wire.list, threads: [] });
  await flush();
  assert.equal(document.querySelector('[data-next-message]'), input);
  assert.equal(input.value, 'still here');
  assert.equal(reads, 4);
  await panel.destroy();
  assert.equal(timers.size, 0);
});

test('an unchanged Recent refresh leaves the saved draft recovery action focused', async t => {
  const dom = new JSDOM('<div id="host"></div>', { pretendToBeVisual: true });
  const { document } = dom.window, scope = { namespace: 'b'.repeat(64), connectionGeneration: '1' };
  const boundary = createThreadShellBoundary({ readScope: async () => scope });
  const store = storeFixture();
  await store.transact(tx => tx.put(JSON.stringify(['public-opening-v2', scope.namespace]), {
    draft: '', refused: [{ request_id: 'earlier', input: 'Save for later' }],
  }));
  let tick, reads = 0;
  const env = Object.create(dom.window);
  env.setTimeout = fn => { tick = fn; return fn; };
  env.clearTimeout = () => {};
  const cc = { async threadScopeGet() { return scope; },
    async threadList() { reads++; return { ...wire.list, start_protocol: 'composite_v2' }; } };
  const panel = await mountThreadPanel(document.querySelector('#host'), { cc, boundary, env, openStore: async () => store });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  await flush();
  const resume = document.querySelector('.thread-recovery button');
  assert.equal(resume.textContent, 'Resume');
  resume.focus();
  assert.equal(document.activeElement, resume);
  tick(); await flush();
  assert.equal(reads, 2);
  assert.equal(document.activeElement, resume);
});

test('Recent keeps keyboard focus on the same result across reorder', async t => {
  let reads = 0;
  const id = 'thr-' + '1'.repeat(32);
  const row = wire.list.threads[0];
  const page = await recordPanel(t, { select: false, list: () => ({ ...wire.list, threads: [
    { ...row, last_visible_at: '2026-12-20T00:00:00Z' },
    { ...row, thread_id: id, canonical_thread_id: id, title: 'Later',
      last_visible_at: ++reads > 1 ? '2026-12-21T00:00:00Z' : '2026-12-19T00:00:00Z' },
  ] }) });
  Object.defineProperty(page.doc, 'hidden', { value: false });
  page.button('Recent').click(); await flush();
  const first = page.doc.querySelector('.threads-row');
  assert.equal(first.getAttribute('aria-label'), 'Open Existing');
  first.focus(); await page.refresh();
  assert.equal(page.doc.querySelector('.threads-row').getAttribute('aria-label'), 'Open Later');
  assert.equal(page.doc.activeElement.getAttribute('aria-label'), 'Open Existing');
});

for (const picker of [false, true]) {
  for (const outcome of ['pending', 'overloaded', 'denied']) {
    test(`passive Recent read ${outcome} during ${picker ? 'picker' : 'first message'} dispatch`, async t => {
      let lists = 0, release, start, armed = false;
      const advertised = { ...wire.list, view: 'open_attention', start_protocol: 'composite_v2', chat_spawn: picker };
      const page = await recordPanel(t, { select: false,
        onNavigate: (_, open) => { if (open) start = open; },
        onScopeCheck() {
          if (armed) { armed = false; if (outcome !== 'pending') release(); }
        },
        list() {
          if (++lists !== 2) return advertised;
          return new Promise((resolve, reject) => {
            release = () => outcome === 'pending' ? resolve(advertised) : reject({
              type: 'thread_ledger.thread.list.error',
              error_code: outcome === 'overloaded' ? 'server_overloaded' : 'thread_ledger_unauthorized',
              retryable: outcome === 'overloaded',
            });
          });
        },
        reply: () => picker ? { chat: { stream_id: 'fixture:chat', generation: 'g1' } }
          : { state: 'saved', dispatch_id: 'fixture-start' } });
      Object.defineProperty(page.doc, 'hidden', { value: false });
      await page.refresh();
      assert.equal(lists, 2);
      page.button('New thread').click(); await flush();
      if (picker) {
        armed = true;
        await start({ idempotencyKey: 'choice-id', hostId: 'host', provider: 'provider', model: 'model',
          effort: 'high', catalogVersion: '1', resolutionSource: 'test' });
      } else {
        const draft = page.doc.querySelector('[aria-label="First message"]');
        draft.value = 'Open once';
        draft.dispatchEvent(new page.doc.defaultView.Event('input'));
        await flush();
        armed = true;
        page.button('Send').click();
      }
      await flush(); await flush();
      assert.equal(armed, false);
      const type = picker ? 'thread_ledger.thread.spawn' : startV2;
      const starts = page.calls(type);
      assert.equal(starts.length, Number(outcome !== 'denied'));
      if (starts.length) {
        const before = page.frames.slice(0, page.frames.indexOf(starts[0]));
        assert.equal(before.filter(f => f.type === 'thread_ledger.thread.list').length, 2, 'no opening preflight');
        assert.equal(picker ? starts[0].request_id : starts[0].input, picker ? 'choice-id' : 'Open once');
      }
      if (outcome === 'pending') release();
      await flush();
      assert.equal(page.calls(type).length, starts.length, 'no extra send on poll completion');
    });
  }
}

test('Overdue follows the visible publication and ignores a late result after switching scope', async () => {
  const { promiseMarkers } = require('../renderer/next/promise_markers');
  const { window } = new JSDOM('<main><article></article><article></article></main>');
  const host = window.document.querySelector('main');
  const [first, second] = host.children;
  first.dataset.transcriptKey = JSON.stringify(['s', 'a']);
  second.dataset.transcriptKey = JSON.stringify(['s', 'b']);
  let resolve, pending;
  const cc = { threadScopeGet: async () => ({ namespace: 'x', connectionGeneration: '1' }),
    webConnectionState: () => ({ open: true, epoch: 1 }),
    promiseCheckins: () => new Promise(done => { resolve = done; }) };
  const markers = promiseMarkers(cc, { setTimeout: cb => { pending = cb; }, clearTimeout: () => {} });
  const pairs = [['a', 'first'], ['b', 'second']];
  const reply = overdue => ({ type: 'assistant.owed.checkins.ok', as_of: '2030-01-01T00:00:00Z',
    checkins: [{ publication_key: 'first', overdue, due_at: '2030-01-01T00:00:01Z' }] });
  const flush = () => new Promise(done => setImmediate(done));
  markers.show(host, 'thread', 'one', pairs);
  await flush(); resolve(reply(false)); await flush();
  assert.equal(host.textContent, '');
  void pending(); await flush(); resolve(reply(true)); await flush();
  assert.equal(first.textContent, 'Overdue');
  assert.equal(second.textContent, '');
  const healthy = cc.promiseCheckins;
  cc.promiseCheckins = async () => { throw Object.assign(new Error('Thread read timed out'), {code:'thread_read_timeout'}); };
  await pending();
  assert.equal(first.textContent, 'Overdue');
  cc.promiseCheckins = async () => { throw new Error('Thread authorization changed'); };
  await pending();
  assert.equal(first.textContent, '');
  cc.promiseCheckins = healthy;
  void pending(); await flush(); const stale = resolve;
  markers.show(host, 'home', 'two', pairs);
  await flush(); stale(reply(true)); resolve(reply(false)); await flush();
  assert.equal(host.textContent, '');
  markers.clear();
  window.close();
});

test('earlier home history scopes overdue to the visible private publication and clears on close', async () => {
  const { promiseMarkers } = require('../renderer/next/promise_markers');
  const { window } = new JSDOM('<main><article></article><article></article></main>');
  const host = window.document.querySelector('main');
  const rows = ['private', 'other'].map((subjectStream, index) => {
    const identity = ['publication', subjectStream, 'receipt'];
    host.children[index].dataset.transcriptKey = JSON.stringify(['', JSON.stringify(identity)]);
    return { subjectStream, subjectKind: 'publication', subjectId: 'receipt', identity };
  });
  const reads = [];
  const markers = promiseMarkers({ threadScopeGet: async () => ({ namespace: 'x', connectionGeneration: '1' }),
    webConnectionState: () => ({ open: true, epoch: 1 }),
    promiseCheckins: async (...args) => {
      reads.push(args);
      return { type: 'assistant.owed.checkins.ok', as_of: '2030-01-01T01:00:00Z',
        checkins: [{ publication_key: 'receipt', overdue: true, due_at: '2030-01-01T00:00:00Z' }] };
    } }, window);
  markers.showHistory(host, 'home', 'private', rows);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(reads, [['x', 'home', 'private']]);
  assert.equal(host.firstChild.textContent, 'Overdue');
  assert.equal(host.lastChild.textContent, '');
  markers.clear();
  assert.equal(host.textContent, '');
  window.close();
});

test('thread selection marks only the visible publication and keeps its original request pairing', async t => {
  const dom = new JSDOM('<main></main>');
  const host = dom.window.document.querySelector('main');
  const scope = { namespace: 'a'.repeat(64), connectionGeneration: '1' };
  const boundary = createThreadShellBoundary({ readScope: async () => scope });
  const reads = [];
  const cc = {
    threadScopeGet: async () => scope, webConnectionState: () => ({ open: true, epoch: 1 }),
    threadList: async () => wire.list, threadShow: async () => wire.show, threadTimeline: async () => wire.timeline,
    promiseCheckins: async (...args) => {
      reads.push(args);
      return { type: 'assistant.owed.checkins.ok', as_of: '2030-01-01T10:00:00Z',
        checkins: wire.timeline.entries.slice(0, 4).map(entry => ({
          publication_key: entry.subject_id, overdue: true, due_at: '2030-01-01T09:00:00Z',
        })) };
    },
  };
  const panel = await mountThreadPanel(host, { cc, boundary, env: dom.window, openStore: async () => storeFixture() });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  host.querySelector('[aria-label="Open Existing"]').click();
  await flush(); await flush(); await flush();
  assert.deepEqual(reads, [[scope.namespace, 'thread', wire.list.threads[0].thread_id]]);
  const flags = host.querySelectorAll('[data-check-in="overdue"]');
  assert.equal(flags.length, 1);
  const answer = flags[0].closest('article');
  assert.match(answer.textContent, /Overdue/);
  assert.equal([...answer.querySelectorAll('.slot-chat-line')].map(row => row.textContent.trim()).join(''), wire.timeline.entries[0].text.replace('\n', ''));
  const input = [...host.querySelectorAll('article.slot-chat-row.is-user')].find(row => row.querySelector('.slot-chat-user-bubble')?.textContent.replace(/\s/g, '') === wire.timeline.entries[1].text.replace(/\s/g, ''));
  assert.ok(input);
  assert.equal(input.querySelector('.slot-chat-user-bubble').textContent.replace(/\s/g, ''), wire.timeline.entries[1].text.replace(/\s/g, ''));
  assert.equal(input.dataset.threadRequestId, wire.timeline.entries[1].request_id);
  assert.equal(answer.dataset.threadRequestId, input.dataset.threadRequestId);
});

test('installed check-in proof rejects a wrong local time, duplicate or different receipt in the real transcript', () => {
  const { samplePublication, expectedTime } = require('./e2e/lib/thread_promises_scenario');
  const { renderLedgerHistory } = require('../renderer/next/chat');
  const dom = new JSDOM('<main></main>', { runScripts: 'outside-only' });
  const env = dom.window;
  env.eval(chatView); env.PentacleChatView = env.chatView;
  const host = env.document.querySelector('main');
  const receipt = { message: 'Fixture thread waiting', when: '2030-01-01T08:01:00.123456Z',
    created_at: '2030-01-01T07:01:00Z', publication_key: 'thread-post:one:open' };
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const expected = expectedTime(receipt, zone === 'Etc/Unknown' ? undefined : zone);
  const entry = { identity: ['publication', 'thread:one', receipt.publication_key],
    kind: 'reply', happenedAt: receipt.created_at, text: receipt.message + '\n\nNext update by ' + receipt.when };
  const sample = () => samplePublication(env, 'main', 'thread', 'one', receipt, expected);
  renderLedgerHistory(host, [entry]);
  assert.equal(sample().matches, true);
  const other = { ...entry, identity:['publication','thread:one','other'], text:'Separate record' };
  renderLedgerHistory(host, [entry, other]);
  const badge = env.document.createElement('strong');
  badge.dataset.checkIn = 'overdue';
  const articles = host.querySelectorAll('[data-transcript-key]');
  const correct = [...articles].find(row => row.textContent.includes(receipt.message));
  const adjacent = [...articles].find(row => row !== correct);
  adjacent.append(badge);
  assert.equal(sample().flags, 1);
  assert.equal(sample().marked, false);
  correct.append(badge);
  assert.equal(sample().marked, true);
  renderLedgerHistory(host, [{...entry, text:receipt.message}, {...other, text:other.text + '\nNext update by ' + receipt.when}]);
  assert.equal(sample().matches, false);
  renderLedgerHistory(host, [entry, entry]);
  assert.equal(sample().matches, false);
  renderLedgerHistory(host, [{ ...entry, identity: ['publication', 'thread:one', 'another'] }]);
  assert.equal(sample().matches, false);
  renderLedgerHistory(host, [{ ...entry, text: entry.text.replace('08:01', '08:02') }]);
  assert.equal(sample().matches, false);
  env.close();
});

for (const kind of ['home','thread']) test('Overdue survives ' + kind + ' history growth on timeout only in scope', async () => {
  const { promiseMarkers } = require('../renderer/next/promise_markers');
  const { window } = new JSDOM('<main><article></article><article></article></main>');
  const host = window.document.querySelector('main');
  const [first, second] = host.children;
  first.dataset.transcriptKey = JSON.stringify(['s','a']);
  second.dataset.transcriptKey = JSON.stringify(['s','b']);
  let epoch = 1, namespace = 'viewer', pending;
  const cc = { threadScopeGet: async () => ({ namespace, connectionGeneration:String(epoch) }),
    webConnectionState: () => ({ open:true, epoch }),
    promiseCheckins: async () => ({ type:'assistant.owed.checkins.ok', as_of:'2030-01-01T00:00:00Z',
      checkins:[{publication_key:'first',overdue:true}] }) };
  const markers = promiseMarkers(cc, { setTimeout: cb => { pending = cb; }, clearTimeout: () => {} });
  const flush = () => new Promise(done => setImmediate(done));
  const pairs = [['a','first'],['b','second']];
  markers.show(host, kind, 'one', pairs.slice(0,1));
  await flush();
  assert.equal(first.textContent, 'Overdue');
  cc.promiseCheckins = async () => { throw Object.assign(new Error(), {code:'thread_read_timeout'}); };
  markers.show(host, kind, 'one', pairs);
  assert.equal(first.textContent, 'Overdue', 'same generation keeps its flag synchronously');
  await flush();
  assert.equal(first.textContent, 'Overdue');
  assert.equal(second.textContent, '');
  markers.show(host, kind, 'one', pairs.slice(1));
  await flush();
  assert.equal(host.textContent, '');
  markers.show(host, kind, 'one', pairs);
  await flush();
  assert.equal(first.textContent, 'Overdue');
  namespace = 'other';
  await pending();
  assert.equal(host.textContent, '');
  epoch++;
  markers.show(host, kind, 'one', pairs);
  await flush();
  assert.equal(host.textContent, '');
  markers.clear(); window.close();
});

test('installed inventory proof rejects private previews, IDs, hidden hits and inflated counts', () => {
  const { verifyInventory } = require('./e2e/lib/thread_promises_scenario');
  const expected = { ids:['visible'], count:1, title:'Same title', preview:'Ordinary' };
  const list = { threads:[{ thread_id:'visible', title:expected.title, preview:'Ordinary' }] };
  const rendered = [{ id:'visible', title:expected.title, preview:'Ordinary', text:'Same title Ordinary' }];
  assert.equal(verifyInventory(expected, list, rendered, 'private-id'), true);
  for (const altered of [{count:2}, {total:2}, {results:['Fixture home waiting']},
      {threads:[{...list.threads[0],preview:'private-id'}]}, {threads:[...list.threads,...list.threads]}]) {
    assert.equal(verifyInventory(expected, {...list,...altered}, rendered, 'private-id'), false);
  }
  for (const altered of [{id:'other'}, {title:'missing'}, {preview:'wrong'}, {text:'Fixture home update'}]) {
    assert.equal(verifyInventory(expected, list, [{...rendered[0],...altered}], 'private-id'), false);
  }
});

test('a replaced check-in read cannot resurrect a delayed, closed or revoked receipt', async () => {
  const { promiseMarkers } = require('../renderer/next/promise_markers');
  const { window } = new JSDOM('<main><article></article></main>');
  const host = window.document.querySelector('main');
  host.firstChild.dataset.transcriptKey = JSON.stringify(['s','a']);
  let open = true, timer, finish;
  const flush = () => new Promise(done => setImmediate(done));
  const cc = { threadScopeGet: async () => ({ namespace:'session', connectionGeneration:'1' }),
    webConnectionState: () => ({ open, epoch:1 }),
    promiseCheckins: async () => new Promise(resolve => { finish = checkins =>
      resolve({type:'assistant.owed.checkins.ok', as_of:'2030-01-01T00:00:00Z', checkins}); }) };
  const markers = promiseMarkers(cc, {setTimeout: cb => {timer = cb;}, clearTimeout: () => {}});
  const current = [['a','first']], older = [...current, ['b','second']];
  const due = [{publication_key:'first', overdue:true}];
  const read = async pairs => { markers.show(host, 'thread', 'one', pairs); await flush(); return finish; };
  (await read(current))(due); await flush();
  assert.equal(host.textContent, 'Overdue');
  const prior = await read(older);
  (await read(current))([{publication_key:'delayed', overdue:false, due_at:'2030-01-02T00:00:00Z'}]);
  await flush();
  prior(due); await flush();
  assert.equal(host.textContent, '');
  const outstanding = timer(); await flush();
  finish(due); await outstanding;
  assert.equal(host.textContent, 'Overdue');
  (await read(older))([]); await flush();
  assert.equal(host.textContent, '');
  (await read(current))(due); await flush();
  cc.promiseCheckins = async () => { throw new Error('scope_denied'); };
  await timer();
  assert.equal(host.textContent, '');
  open = false;
  markers.show(host, 'thread', 'one', older);
  assert.equal(host.textContent, '');
  markers.clear(); window.close();
});

const originalChat = { stream_id: 'fixture:alex', generation: 'first' };
const newRecordLead = { ...wire.show, append_protocol: 'composite_v2', pending_protocol: 'composite_v2', append_target: null };
async function priorChatStore(t) {
  const page = await recordPanel(t, { show: () => ({ ...wire.show, lead: originalChat, chat: originalChat, append_target: null }) });
  assert.equal(page.input, null);
  await page.close();
  return page.store;
}
for (const show of [wire.show, newRecordLead]) {
  test('manual lead change reopens a cached profile and sends once via ' + show.append_protocol, async t => {
    const store = await priorChatStore(t);
    const page = await recordPanel(t, { store, show: () => show, reply: frame => ({
      state: frame.type === appendV2 ? 'saved' : 'admitted', dispatch_id: 'route' }) });
    assert.ok(page.input);
    const appends = () => page.frames.filter(f => /thread\.append\.v[12]$/.test(f.type));
    assert.equal(appends().length, 0);
    await page.send('One message for the new lead');
    assert.equal(appends().length, 1);
    assert.equal(appends()[0].input, 'One message for the new lead');
    assert.deepEqual(appends()[0].expected_lead, show.append_target ?? undefined);
  });
}

test('manual lead change refuses an unverified route and never adopts a different native Chat', async t => {
  const store = await priorChatStore(t);
  for (const change of [{ append_target: null, append_protocol: 'composite_v1' }, { lead_qualifies: false },
    { lead: originalChat }, { lead: { ...originalChat, generation: 'changed' } }, { chat: null },
    { chat: wire.show.lead }, { merged_into: 'other' }, { canonical_thread_id: 'other' },
    { append_target: originalChat }, { append_protocol: 'composite_v1', append_target: originalChat }]) {
    const page = await recordPanel(t, { store, show: () => ({ ...newRecordLead, ...change }) });
    assert.equal(page.input, null, JSON.stringify(change));
    await page.close();
  }
});

test('manual lead change checks the exact record destination again before sending', async t => {
  const store = await priorChatStore(t);
  for (const read of [() => { throw new Error('timeout'); }, () => ({ ...newRecordLead, lead: originalChat }),
    () => ({ ...newRecordLead, lead: { ...newRecordLead.lead, generation: 'changed' } })]) {
    let fresh = true;
    const page = await recordPanel(t, { store, show: () => fresh ? newRecordLead : read() });
    assert.ok(page.input); fresh = false;
    await page.send('Keep this draft');
    assert.equal(page.calls(appendV2).length, 0);
    assert.equal(page.input.value, 'Keep this draft');
    await page.close();
  }
});

test('manual lead change polls an unresolved record without automatically dispatching it again', async t => {
  let now = Date.now();
  t.mock.method(Date, 'now', () => now);
  const store = await priorChatStore(t);
  const page = await recordPanel(t, { store, show: () => newRecordLead, reply(frame) {
    if (frame.type === lookupV2) return { original_request_id: frame.original_request_id, state: 'unknown' };
    if (frame.type === appendV2) throw new Error('no acknowledgment');
  } });
  await page.send('Only by explicit choice');
  await page.refresh(); now += 60000; await page.refresh();
  assert.equal(page.calls(lookupV2).length, 2);
  assert.equal(page.calls(appendV2).length, 1);
});

test('mounted By lane reacts to inventory alone and retains opening draft, focus and authorized rows', async t => {
  const dom = new JSDOM('<div id="host"></div>', { pretendToBeVisual: true });
  const { document } = dom.window, scope = { namespace: 'a'.repeat(64), connectionGeneration: '1' };
  const rows = [{ ...wire.list.threads[0], filing: { home_lane: 'a', color_key: 'gray' } },
    { ...wire.list.threads[1], filing: { home_lane: 'b', color_key: 'gray' } }];
  let reads = 0, listener, removed = 0, connectionEpoch = 1, scopeLost = 0;
  let current = { inventory: { lanes: [{ lane_id: 'a', title: 'Same' }, { lane_id: 'b', title: 'Same' }] }, inventoryCurrent: true };
  const cc = { threadScopeGet: async () => scope, webConnectionState: () => ({ open: true, epoch: connectionEpoch }), threadList: async () => {
    reads++; return { ...wire.list, threads: rows, start_protocol: 'composite_v2' };
  } };
  const panel = await mountThreadPanel(document.querySelector('#host'), {
    cc, env: dom.window, boundary: createThreadShellBoundary({ readScope: async () => scope }),
    openStore: async () => storeFixture(),
    getInventory: () => current, subscribeInventory(fn) { listener = fn; return () => { removed++; }; },
    onScopeLost() { scopeLost++; },
  });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  document.querySelector('.threads-tabs button:last-child').click();
  const headings = () => [...document.querySelectorAll('.threads-group-name')].map(n => n.textContent);
  assert.deepEqual(headings(), ['Same', 'Same']);
  document.querySelector('.threads-group[aria-expanded=false]').click();
  [...document.querySelectorAll('button')].find(button => button.textContent === 'New thread').click();
  await flush();
  const opening = document.querySelector('[aria-label="First message"]');
  opening.value = 'Keep my draft'; opening.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  opening.focus(); opening.setSelectionRange(2, 5);
  current = { inventory: { lanes: [{ lane_id: 'a', title: 'Renamed' }, { lane_id: 'b', title: 'Same' }] }, inventoryCurrent: true };
  listener();
  assert.deepEqual(headings(), ['Renamed', 'Same']);
  assert.equal(document.activeElement, opening);
  assert.equal(opening.value, 'Keep my draft');
  assert.deepEqual([opening.selectionStart, opening.selectionEnd], [2, 5]);
  current = { ...current, inventoryCurrent: false }; listener();
  assert.deepEqual(headings(), ['Lane unavailable', 'Lane unavailable']);
  assert.equal(document.querySelectorAll('.threads-row').length, 2);
  assert.equal(reads, 1);
  connectionEpoch = 2;
  current = { ...current, inventoryCurrent: true }; listener();
  assert.equal(scopeLost, 1);
  assert.deepEqual(headings(), []);
  assert.equal(document.querySelectorAll('.threads-row').length, 0);
  assert.equal(reads, 1);
  await panel.destroy();
  assert.equal(removed, 1);
  const after = document.querySelector('#host').innerHTML;
  listener();
  assert.equal(document.querySelector('#host').innerHTML, after);
});

function observeThreadPanel(onState) {
  // Observe the existing adapter callback without adding a display or test hook to production.
  const adapterModule = require('../renderer/next/thread_read_session');
  const create = adapterModule.createFixtureReadAdapter;
  const panelPath = require.resolve('../renderer/next/thread_panel');
  const savedModule = require.cache[panelPath];
  adapterModule.createFixtureReadAdapter = options => create({ ...options, onChange(state) {
    onState(state); options.onChange(state);
  } });
  let mount;
  try {
    delete require.cache[panelPath];
    const observed = require(panelPath).mountThreadPanel;
    mount = (host, options) => { installSharedChatView(host.ownerDocument.defaultView); return observed(host, options); };
  } finally {
    require.cache[panelPath] = savedModule;
    adapterModule.createFixtureReadAdapter = create;
  }
  return mount;
}

test('mounted native refresh accepts current detail without extra show or send authority', async t => {
  let snapshot;
  const mount = observeThreadPanel(state => { snapshot = state; });
  let show = { ...wire.show, lead: originalChat, chat: originalChat, append_target: null,
    waiting_for_operator: ['q-one'], revision: 'first' };
  const page = await recordPanel(t, { mount, show: () => show });
  assert.deepEqual(snapshot.context.detailFacts.linkedOpenQuestionIds, ['q-one']);
  assert.equal(snapshot.context.appendTarget, null);
  assert.equal(page.input, null);
  show = { ...show, revision: 'next', waiting_for_operator: [] };
  await page.refresh();
  assert.deepEqual(snapshot.context.detailFacts.linkedOpenQuestionIds, []);
  assert.equal(snapshot.context.detailFacts.revision, 'next');
  assert.equal(page.calls('thread_ledger.thread.show').length, 2);
  assert.equal(page.calls('thread_ledger.timeline').length, 2);
  assert.equal(page.doc.querySelector('[data-next-message]'), null);
  assert.equal(page.frames.filter(f => /thread\.append\.v[12]$/.test(f.type)).length, 0);
  show = { ...show, waiting_for_operator: [null] };
  await page.refresh();
  assert.equal(snapshot.context.detailFacts, null);
  assert.equal(page.calls('thread_ledger.thread.show').length, 3);
});

test('mounted ledger refresh expires details while retaining draft, cursor and send control', async t => {
  let snapshot;
  const mount = observeThreadPanel(state => { snapshot = state; });
  const page = await recordPanel(t, { mount, show: () => ({ ...wire.show, waiting_for_operator: ['q-one'] }) });
  assert.deepEqual(snapshot.context.detailFacts.linkedOpenQuestionIds, ['q-one']);
  assert.ok(page.input);
  const cursor = snapshot.nextKey;
  page.input.value = 'Keep this draft';
  page.input.dispatchEvent(new page.doc.defaultView.Event('input', { bubbles: true }));
  await flush();
  const send = page.button('Send'), wasDisabled = send.disabled;
  await page.refresh();
  assert.equal(snapshot.context.detailFacts, null);
  assert.deepEqual(snapshot.nextKey, cursor);
  assert.equal(page.doc.querySelector('[data-next-message]'), page.input);
  assert.equal(page.input.value, 'Keep this draft');
  assert.equal(page.button('Send').disabled, wasDisabled);
  assert.equal(page.calls('thread_ledger.thread.show').length, 2, 'filing refresh reuses the authorized contextual read');
  assert.equal(page.calls('thread_ledger.timeline').length, 2);
  assert.equal(page.frames.filter(f => /thread\.append\.v[12]$/.test(f.type)).length, 0);
});

const threadName = page => page.doc.querySelector('.threads-detail .next-chat-title span').textContent;

test('a rename made elsewhere shows at the top of the open thread and in its empty message box after one refresh', async t => {
  let title = wire.show.title;
  const page = await recordPanel(t, { show: () => ({ ...noLead, title }) });
  assert.equal(threadName(page), 'Existing');
  assert.equal(page.input.placeholder, 'Message Existing');
  title = 'Renamed elsewhere';
  await page.refresh();
  assert.equal(threadName(page), 'Renamed elsewhere');
  assert.equal(page.doc.querySelector('[data-next-message]'), page.input);
  assert.equal(page.input.placeholder, 'Message Renamed elsewhere');
  assert.equal(page.calls('thread_ledger.thread.show').length, 2, 'the name comes with the ordinary refresh');
  assert.equal(page.calls('thread_ledger.timeline').length, 2);
});

test('an older answer that arrives after the new name does not bring the old name back', async t => {
  let title = wire.show.title, hold = false, answerOld;
  const page = await recordPanel(t, { show: () => {
    const reply = { ...noLead, title };
    return hold ? new Promise(resolve => { answerOld = () => resolve(reply); }) : reply;
  } });
  Object.defineProperty(page.doc, 'hidden', { configurable: true, value: false });
  hold = true;
  page.doc.defaultView.dispatchEvent(new page.doc.defaultView.Event('focus')); await flush();
  assert.equal(typeof answerOld, 'function', 'the older read is on its way');
  hold = false; title = 'Renamed elsewhere';
  await page.refresh();
  assert.equal(threadName(page), 'Renamed elsewhere');
  answerOld(); await flush(); await flush();
  assert.equal(threadName(page), 'Renamed elsewhere');
  assert.equal(page.input.placeholder, 'Message Renamed elsewhere');
});

test('a rename made elsewhere leaves the draft, the cursor and the reading position alone', async t => {
  let title = wire.show.title;
  const page = await recordPanel(t, { show: () => ({ ...noLead, title }) });
  const env = page.doc.defaultView, history = page.doc.querySelector('.threads-history');
  Object.defineProperty(history, 'scrollHeight', { configurable: true, value: 500 });
  Object.defineProperty(history, 'clientHeight', { configurable: true, value: 100 });
  history.scrollTop = 40;
  page.input.focus();
  page.input.value = 'Keep this draft';
  page.input.dispatchEvent(new env.Event('input', { bubbles: true })); await flush();
  page.input.setSelectionRange(2, 5);
  title = 'Renamed elsewhere';
  await page.refresh();
  assert.equal(threadName(page), 'Renamed elsewhere');
  assert.equal(page.doc.querySelector('[data-next-message]'), page.input);
  assert.equal(page.doc.activeElement, page.input);
  assert.equal(page.input.value, 'Keep this draft');
  assert.deepEqual([page.input.selectionStart, page.input.selectionEnd], [2, 5]);
  assert.equal(history.scrollTop, 40);
  assert.equal(page.input.placeholder, 'Message Renamed elsewhere', 'the words are right once the box is empty again');
});

test('a rename made elsewhere leaves a running recording alone and its words are still sent', async t => {
  let title = wire.show.title;
  const page = await recordPanel(t, { show: () => ({ ...withMedia(), title }), reply: savedMedia, media: {
    chatUploadBlob: async () => uploaded, chatTranscribeBlob: async () => ({ ok: true, text: 'Spoken words' }) } });
  const env = installVoiceCapture(page); page.input.dispatchEvent(new env.Event('input')); await flush();
  page.doc.querySelector('[data-next-mic]').click(); await flush();
  const stop = page.doc.querySelector('[data-next-voice-send]');
  assert.ok(stop, 'the recording runs');
  title = 'Renamed elsewhere';
  await page.refresh();
  assert.equal(threadName(page), 'Renamed elsewhere');
  assert.equal(page.doc.querySelector('[data-next-voice-send]'), stop);
  assert.equal(page.doc.querySelector('[data-next-voice-panel]').hidden, false);
  assert.equal(page.calls(appendV2).length, 0);
  stop.click(); for (let i = 0; i < 5; i++) await flush();
  assert.deepEqual(page.calls(appendV2).map(frame => frame.input), ['Spoken words']);
  assert.equal(page.doc.querySelector('[data-next-message]'), page.input);
  assert.equal(page.input.placeholder, 'Message Renamed elsewhere');
});

test('published thread Design renders the shared button, exact screen and PNG fallback on reopen', async () => {
  const { readTimelinePage } = require('../renderer/next/threads_read_model');
  const { renderLedgerHistory, chatFor } = require('../renderer/next/chat');
  const { hydrateDesignPreviews } = require('../renderer/next/design_links');
  const dom = new JSDOM('<main></main>', { runScripts: 'outside-only' });
  const env = dom.window, host = env.document.querySelector('main');
  env.eval(chatView); env.PentacleChatView = env.chatView;
  const sha = 'b'.repeat(64), dashboard_link = { dashboard: 'design', target: {
    project_id: 'example', design_id: 'orders', view_id: 'phone',
  }, title: 'Phone screen', subtitle: 'Orders', revision_id: 'a'.repeat(64) };
  const row = { ...wire.timeline.entries[0], dashboard_link, attachments: [{ key: sha, mime: 'image/png' }] };
  const page = { ...wire.timeline, entries: [row], next_key: [row.happened_at, row.subject_id, row.subject_kind, row.subject_stream] };
  try {
    for (let opening = 0; opening < 2; opening++) {
      chatFor(host).destroy(); host.replaceChildren();
      const projected = readTimelinePage(page).entries;
      renderLedgerHistory(host, projected);
      const button = host.querySelector('[data-next-design-link]');
      assert.ok(button, 'Design preview button is missing');
      assert.equal(button.dataset.nextDesignLink, '/next/design/example/orders/phone?rev=' + dashboard_link.revision_id);
      assert.match(button.textContent, /Phone screen/);
      const img = button.querySelector('img');
      assert.equal(img.dataset.png, sha);
      const requests = [];
      hydrateDesignPreviews(host, async key => { requests.push(key); return { ok:true, content_b64:'fixture' }; });
      img.dispatchEvent(new env.Event('error'));
      await flush();
      assert.deepEqual(requests, [sha]);
      img.dispatchEvent(new env.Event('load'));
      assert.equal(img.parentElement.hidden, false);
    }
    for (const patch of [{ full_text:false }, { source_missing:true }]) {
      renderLedgerHistory(host, readTimelinePage({...page, entries:[{...row, ...patch}]}).entries);
      assert.equal(host.querySelector('[data-next-design-link]'), null);
    }
  } finally { dom.window.close(); }
});

for (const loaded of [true, false]) for (const compactKind of ['direct_message', 'direct_reply']) {
  test(`combined Status keeps the ${loaded ? 'loaded' : 'off-page'} ${compactKind} preview inert and opens the full source`, async t => {
    const message = { subject_kind: 'direct_message', subject_stream: 'example:first', subject_id: 'request-a',
      happened_at: '2026-12-20T03:00:01Z' };
    const reply = { subject_kind: 'direct_reply', subject_stream: 'example:second', subject_id: '42',
      happened_at: '2026-12-20T03:00:02Z' };
    const [compact, full] = compactKind === 'direct_message' ? [message, reply] : [reply, message];
    const words = 'Read the entire plan. ' + 'Bring a sample. '.repeat(24) + 'Keep the final copy.';
    const rows = [reply, message].map(source => ({
      ...source, entry_kind: source.subject_kind, author: source === message ? 'operator' : source.subject_stream,
      source_missing: false, detail: '', pointer: {}, opening_words: source === compact ? 'Only the opening' : 'Read the entire plan.',
      ...(source === full ? { full_text: true, text: words }
        : source === reply ? { full_text: false, text: 'Only the opening' } : {}),
    }));
    // Loaded rows must work with an older Status response. Off-page availability comes from the reference.
    const saved_at = '2026-12-20T03:00:04Z';
    const decisions = [
      { sequence: 2, kind: 'decision', active: true, saved_at, choice: 'Use the sample', reason: 'Keep the colour consistent',
        source: loaded ? compact : { ...compact, full_text: false } },
      { sequence: 1, kind: 'decision', active: true, saved_at, choice: 'Keep a copy',
        source: loaded ? full : { ...full, full_text: true } },
    ];
    const page = await recordPanel(t, {
      timeline: frame => frame.anchor_key ? { ...timelinePage(rows.filter(row => row.full_text)), request_id: frame.request_id }
        : timelinePage(loaded || frame.after_key ? rows : wire.timeline.entries.slice(0, 2), !loaded && !frame.after_key),
      reply: frame => frame.type === 'thread_ledger.thread.status' ? {
        current: { objective: null, checks: [], decisions, progress: null }, events: decisions, next_before: null,
        freshness: { objective_present: false, last_visible_save_at: saved_at, progress_at: null, operator_messages_since_save: 0 },
      } : {},
    });
    const { doc } = page;
    const env = doc.defaultView;
    env.requestAnimationFrame = fn => { fn(); return 1; };
    env.HTMLElement.prototype.getBoundingClientRect = function () {
      return this.matches('.threads-history,[data-transcript-key]') ? { top: 0, bottom: 100, height: 100, width: 100 }
        : { top: 0, bottom: 0, height: 0, width: 0 };
    };
    const history = doc.querySelector('.threads-history');
    if (loaded) {
      assert.match(history.textContent, /Only the opening/);
      assert.equal(history.querySelector('.threads-entry-label').textContent, 'Preview');
      const line = history.querySelector('.thread-event-line[data-sequence="2"]');
      assert.ok(line.textContent.includes(decisions[0].choice));
      assert.equal(line.querySelector('summary'), null);
    } else assert.ok(!history.textContent.includes(words));
    page.button('Status').click(); await flush();
    const record = sequence => doc.querySelector(`[data-summary-row="record:${sequence}"]`);
    record(2).querySelector('.thread-status-event-copy').click();
    assert.ok(record(2).textContent.includes(decisions[0].choice));
    assert.ok(record(2).textContent.includes(decisions[0].reason));
    assert.equal(record(2).querySelector('.thread-status-link'), null);
    record(1).querySelector('.thread-status-event-copy').click();
    const link = record(1).querySelector('.thread-status-link');
    assert.equal(link.textContent, 'Show in thread');
    link.click(); await flush(); await flush();
    const highlighted = doc.querySelector('.thread-source-highlight');
    assert.ok(highlighted.textContent.includes(words));
    assert.equal(highlighted.querySelector('[data-copy-text]').dataset.copyText, words);
    const anchors = page.calls('thread_ledger.timeline').filter(frame => frame.anchor_key);
    assert.deepEqual(anchors.map(frame => frame.anchor_key), loaded ? [] : [
      [full.happened_at, full.subject_id, full.subject_kind, full.subject_stream],
    ]);
  });
}

test('selected detail reads supplemental status, revalidates the linked question and opens only an exact source', async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = 'a'.repeat(64), store = storeFixture(), sourceCalls = [], opened = [];
  const threadId = wire.show.thread_id, date = '2026-12-19T17:30:00Z';
  const source = { happened_at: date, subject_id: 'older-request', subject_kind: 'direct_message', subject_stream: 'example:chat' };
  const objective = { sequence: 1, kind: 'objective', text: 'Review the result', saved_at: date, source };
  const absentSource = { ...source, subject_id: 'absent-request' };
  const decision = { sequence: 2, kind: 'decision', choice: 'Other decision', active: true, saved_at: date, source: absentSource };
  const exactRow = { ...source, entry_kind: 'direct_message', author: 'Operator', opening_words: 'Exact source body', detail: '', pointer: {}, source_missing: false, full_text: true, text: 'Exact source body' };
  let waiting = ['question-one'], returnNeighbor = false, denied = false, timelines = 0;
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
    async threadList() { return { ...wire.list, threads: wire.list.threads.map(row => ({ ...row, waiting: true })) }; },
    async threadShow() { return { ...wire.show, waiting_for_operator: waiting }; },
    async threadTimeline(_scope, _id, after) { timelines++; return after ? timelinePage([exactRow]) : { ...wire.timeline, has_more: true }; },
    async threadSummary(scope, id, requestId) {
      assert.equal(scope, namespace); assert.equal(id, threadId);
      if (denied) throw Object.assign(new Error('Unavailable'), { code: 'thread_unavailable' });
      return { type: 'thread_ledger.thread.status.ok', thread_id: id, request_id: requestId,
        current: { objective, checks: [], decisions: [decision], progress: null },
        freshness: { objective_present: true, last_visible_save_at: date, progress_at: null, operator_messages_since_save: 3 }, events: [decision, objective], next_before: null };
    },
    async promptList() { return { type: 'prompt.list.ok', questions: waiting.map(question_id => ({ question_id, notification_id: 'notification-' + question_id, state: 'open', envelope: { title: question_id } })) }; },
    async threadQuestion(scope, question_id, request_id) {
      return { type: 'prompt.status.ok', request_id, question: { question_id, current_thread_id: threadId, notification_id: 'notification-' + question_id,
        state: waiting.includes(question_id) ? 'open' : 'answered', envelope: { title: question_id } } };
    },
    async threadSource(scope, id, requestId, key) {
      sourceCalls.push({ scope, id, key });
      const row = returnNeighbor ? { ...exactRow, subject_id: 'neighbor', text: 'Neighbor body' } : exactRow;
      return { type: 'thread_ledger.timeline.ok', request_id: requestId, entries: [row], next_key: [row.happened_at, row.subject_id, row.subject_kind, row.subject_stream] };
    },
  };
  const panel = await mountThreadPanel(dom.window.document.querySelector('#host'), { cc, boundary, env: dom.window, openStore: async () => store, onQuestion: id => opened.push(id) });
  t.after(() => { panel.destroy(); dom.window.close(); });
  const doc = dom.window.document, button = label => [...doc.querySelectorAll('button')].find(b => b.textContent === label || b.getAttribute('aria-label') === label || b.querySelector('b')?.textContent === label);
  dom.window.requestAnimationFrame = fn => { fn(); return 1; };
  dom.window.HTMLElement.prototype.getBoundingClientRect = function () { return this.matches('.threads-history,[data-transcript-key]') ? { top: 0, bottom: 100, height: 100, width: 100 } : { top: 0, bottom: 0, height: 0, width: 0 }; };
  const expand = sequence => doc.querySelector(`[data-summary-row="record:${sequence}"] .thread-status-event-copy`).click();
  doc.querySelector('.threads-row').click(); await flush(); await flush(); await flush();
  const draft = doc.querySelector('[data-next-message]'); draft.value = 'Keep my draft'; draft.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  button('Status').click(); await flush(); await flush();
  const content = doc.querySelector('.thread-status-content'); assert.match(content.textContent, /Review the result/); assert.match(content.textContent, /May be behind/);
  button('question-one').click(); await flush(); await flush(); assert.deepEqual(opened, ['question-one']);
  waiting = ['question-two']; button('question-one').click(); await flush(); await flush(); assert.deepEqual(opened, ['question-one']);
  assert.equal(button('question-one'), undefined); assert.ok(button('question-two'));
  expand(1); button('Show in thread').click(); await flush(); await flush();
  assert.match(doc.querySelector('.thread-source-highlight').textContent, /Exact source body/);
  assert.equal(sourceCalls.length, 1); assert.equal(timelines, 2); assert.deepEqual(sourceCalls[0].key, [date, 'older-request', 'direct_message', 'example:chat']);
  button('‹ Back').click(); returnNeighbor = true;
  expand(2); doc.querySelector('[data-summary-row="record:2"] .thread-status-link').click(); await flush(); await flush(); assert.match(doc.querySelector('.thread-status-panel').textContent, /Source unavailable/); assert.doesNotMatch(doc.body.textContent, /Neighbor body/);
  button('Status').click(); assert.equal(doc.querySelector('[data-next-message]'), draft); assert.equal(draft.value, 'Keep my draft');
  denied = true; button('Status').click(); await flush(); await flush(); assert.match(content.textContent, /Status unavailable/);
  button('Status').click(); assert.equal(doc.querySelector('[data-next-message]'), draft); assert.equal(draft.value, 'Keep my draft');
});

test('ledger conversation prepends an older photo page around a lead change without duplicating recent messages', async t => {
  const newer = { ...wire.timeline.entries[0], subject_id: 'new-reply', happened_at: '2026-12-23T00:41:00Z', text: 'Newer reply' };
  const photo = { ...wire.timeline.entries[1], subject_id: 'early-photo', request_id: 'early-photo', happened_at: '2026-12-22T18:30:00Z', text: 'Older photo', attachments: [{ key: 'a'.repeat(64), mime: 'image/png' }] };
  const oldReply = { ...wire.timeline.entries[0], subject_id: 'early-reply', request_id: 'early-photo', happened_at: '2026-12-22T18:30:10Z', text: 'Older reply' };
  const lead = threadEvent('lead_set', 20, 'fixture:new @ new-generation replaces fixture:old @ old-generation', '2026-12-22T19:00:00Z');
  const page = await recordPanel(t, { timeline: ({ after_key: after }) => after ? timelinePage([lead, oldReply, photo]) : timelinePage([newer], true) });
  const history = page.doc.querySelector('.thread-inner');
  assert.match(history.textContent, /Newer reply/);
  page.button('Show earlier messages').click(); await flush();
  const texts = [...history.querySelectorAll('[data-transcript-key]')].map(row => row.textContent);
  const index = text => texts.findIndex(row => row.includes(text));
  assert.ok(index('Older photo') >= 0 && index('Older photo') < index('Older reply'));
  assert.ok(index('Older reply') < index('Thread lead changed') && index('Thread lead changed') < index('Newer reply'));
  assert.equal(texts.filter(text => text.includes('Newer reply')).length, 1);
  assert.ok(history.querySelector('[data-attachment-key]') || history.querySelector('img'), 'photo is still rendered');
});

for (const mode of ['opening', 'existing']) test(`${mode} thread editor uses the selected Chat microphone`, async t => {
  const captures = [], recorderOptions = { getDeviceId: () => 'preferred-mic' };
  const options = { list: mediaList, show: withMedia, recorderOptions };
  const page = mode === 'opening' ? await openFirstMessage(t, options) : await recordPanel(t, { ...options, list: wire.list });
  const env = installVoiceCapture(page, constraints => captures.push(constraints));
  const input = page.doc.querySelector('[data-next-message]');
  input.dispatchEvent(new env.Event('input')); await flush();
  page.doc.querySelector('[data-next-mic]').click(); await flush();
  assert.deepEqual(captures, [{ audio: { deviceId: { exact: 'preferred-mic' } } }]);
  page.doc.querySelector('[data-next-voice-cancel]').click(); await flush();
});

test('a retained photo send keeps its original time across reopen and joins an exact older echo', async t => {
  const originalTime = '2026-12-22T18:30:00.000Z';
  const clock = t.mock.method(Date, 'now', () => Date.parse(originalTime));
  const first = await recordPanel(t, { show: withMedia, timeline: () => timelinePage([]),
    reply: frame => { if (frame.type === appendV2) throw new Error('fixture connection lost'); return {}; },
    media: { chatUploadBlob: async () => uploaded } });
  await pickPhoto(first);
  first.input.value = 'Old photo'; first.input.dispatchEvent(new first.doc.defaultView.Event('input')); await flush();
  first.button('Send').click(); await flush();
  const [sent] = first.calls(appendV2);
  assert.equal(sent.input, 'Old photo'); assert.equal(sent.attachments.length, 1);
  const [stored] = await first.box.records.list(threadId);
  assert.equal(stored.happenedAt, originalTime);
  assert.equal(Object.hasOwn(sent, 'happenedAt'), false, 'outbox time is local metadata');
  await first.close(); clock.mock.restore();
  const recent = { ...wire.timeline.entries[0], subject_id: 'recent', happened_at: '2026-12-23T00:41:22Z', text: 'Recent reply' };
  const echo = { ...wire.timeline.entries[1], subject_id: 'old-photo-echo', request_id: sent.request_id, happened_at: originalTime,
    text: sent.input, attachments: sent.attachments };
  const reopened = await recordPanel(t, { store: first.store, show: withMedia,
    timeline: ({ after_key: after }) => after ? timelinePage([echo]) : timelinePage([recent], true),
    reply: frame => frame.type === lookupV2 ? { original_request_id: sent.request_id, state: 'unknown' } : {} });
  const rows = () => [...reopened.doc.querySelectorAll('.threads-history [data-transcript-key]')];
  assert.match(rows()[0].textContent, /Old photo/); assert.match(rows()[1].textContent, /Recent reply/);
  const pending = rows()[0], key = pending.dataset.transcriptKey;
  reopened.button('Show earlier messages').click(); await flush();
  assert.equal(rows()[0], pending); assert.equal(rows()[0].dataset.transcriptKey, key);
  assert.equal(rows().filter(row => row.textContent.includes('Old photo')).length, 1);
  assert.match(rows()[0].textContent, /Sent/); assert.equal(reopened.calls(appendV2).length, 0);
});


const voiceOrderRows = page => [...page.doc.querySelectorAll('.threads-history [data-transcript-key]')];
const voiceOrderTexts = page => voiceOrderRows(page).map(row => row.textContent);
const voiceOrderReply = (at, text) => ({ ...wire.timeline.entries[0], happened_at: at, subject_id: text, text, opening_words: text });
const voiceOrderEcho = (sent, at) => ({ ...wire.timeline.entries[1], happened_at: at, subject_id: sent.request_id,
  request_id: sent.request_id, text: sent.input, opening_words: sent.input, ...(sent.voice && { voice: sent.voice }), ...(sent.attachments && { attachments: sent.attachments }) });

for (const skew of ['ahead', 'behind']) test(`confirmed ${skew} clock ignores device time and only a post-receipt latest page retires the row`, async t => {
  const localTime = skew === 'ahead' ? '2026-12-23T00:43:00Z' : '2026-12-22T18:30:00Z';
  t.mock.method(Date, 'now', () => Date.parse(localTime));
  const neighbor = voiceOrderReply('2026-12-23T00:41:00Z', 'Neighbor reply');
  const old = voiceOrderReply('2026-12-22T18:00:00Z', 'Earlier reply');
  let finish, sent, phase = 'initial'; const latest = [];
  const page = await recordPanel(t, { reply(frame) {
    if (frame.type === appendV2) return new Promise(resolve => { finish = resolve; });
    if (frame.type === lookupV2) return { state: 'unknown', original_request_id: frame.original_request_id };
  }, timeline: ({ after_key }) => {
    if (after_key) return timelinePage([phase === 'echo' ? voiceOrderEcho(sent, '2026-12-22T17:30:00Z') : old], phase !== 'echo');
    if (phase === 'initial') return timelinePage([neighbor], true);
    return new Promise((resolve, reject) => latest.push({ resolve, reject }));
  } });
  await page.send('Confirmed input'); [sent] = page.calls(appendV2);
  phase = 'held'; const earlierRead = page.refresh(); await flush();
  assert.equal(latest.length, 1, 'a newest read is already in flight before the receipt');
  finish({ state: 'saved', dispatch_id: 'route' }); await flush();
  assert.equal(latest.length, 2, 'the receipt initiates a separate newest read');
  const projected = () => voiceOrderRows(page).filter(row => row.textContent.includes(sent.input));
  assert.equal(projected().length, 1);
  assert.equal(voiceOrderRows(page).at(-1), projected()[0], 'confirmed projection always stays last');
  assert.doesNotMatch(projected()[0].textContent, /00:43|18:30/);
  latest[0].resolve(timelinePage([neighbor], true)); await earlierRead;
  assert.equal(projected().length, 1, 'earlier-issued newest response cannot retire it');
  page.button('Show earlier messages').click(); await flush();
  assert.equal(projected().length, 1, 'older-only response cannot retire it');
  latest[1].reject(new Error('fixture latest read failed')); await flush();
  assert.equal(projected().length, 1, 'failed latest read proves nothing');
  const afterReceipt = page.refresh(); await flush();
  assert.equal(latest.length, 3);
  latest[2].resolve(timelinePage([neighbor], true)); await afterReceipt;
  assert.equal(projected().length, 0, 'a successful newest page issued after receipt retires off-page projection');
  phase = 'echo'; page.button('Show earlier messages').click(); await flush();
  assert.equal(projected().length, 1, 'the exact older row appears only on its page');
  assert.match(voiceOrderRows(page)[0].textContent, /Confirmed input/);
});

test('a confirmed send is absent on reopening until its exact older page is loaded', async t => {
  const neighbor = voiceOrderReply('2026-12-23T00:41:00Z', 'Recent reply');
  let pendingLatest, phase = 'initial';
  const first = await recordPanel(t, { reply: savedMedia, timeline: () => phase === 'initial' ? timelinePage([neighbor])
    : new Promise(resolve => { pendingLatest = resolve; }) });
  phase = 'hold'; await first.send('Recently confirmed');
  assert.equal(voiceOrderTexts(first).filter(row => row.includes('Recently confirmed')).length, 1);
  assert.equal((await first.box.records.list(threadId))[0].state, 'saved');
  const [sent] = first.calls(appendV2);
  await first.close(); pendingLatest?.(timelinePage([neighbor])); await flush();
  const resumed = await recordPanel(t, { store: first.store, timeline: ({ after_key }) => after_key
    ? timelinePage([voiceOrderEcho(sent, '2026-12-22T18:30:00Z')]) : timelinePage([neighbor], true) });
  assert.equal(voiceOrderTexts(resumed).filter(row => row.includes(sent.input)).length, 0);
  resumed.button('Show earlier messages').click(); await flush();
  assert.equal(voiceOrderTexts(resumed).filter(row => row.includes(sent.input)).length, 1);
  assert.match(voiceOrderTexts(resumed)[0], /Recently confirmed/);
});

test('an offline retry confirmed later uses a temporary tail until its exact echo', async t => {
  t.mock.method(Date, 'now', () => Date.parse('2026-12-22T18:30:00Z'));
  const neighbor = voiceOrderReply('2026-12-23T00:35:00Z', 'Earlier reply');
  let phase = 'initial', finish, sent, later;
  const page = await recordPanel(t, { reply: frame => frame.type === appendV2 ? new Promise(resolve => { finish = resolve; }) : {},
    timeline: () => phase === 'initial' ? timelinePage([neighbor]) : new Promise(resolve => { later = resolve; }) });
  Object.defineProperty(page.doc.defaultView.navigator, 'onLine', { value: false, configurable: true });
  await page.send('Late retry'); assert.equal(page.calls(appendV2).length, 0);
  assert.match(voiceOrderTexts(page)[0], /Late retry/, 'unconfirmed row retains its provisional time');
  Object.defineProperty(page.doc.defaultView.navigator, 'onLine', { value: true });
  page.button('Retry').click(); await flush(); [sent] = page.calls(appendV2);
  phase = 'hold'; finish(savedMedia()); await flush();
  assert.match(voiceOrderTexts(page).at(-1), /Late retry/);
  later(timelinePage([voiceOrderEcho(sent, '2026-12-23T00:38:00Z'), neighbor])); await flush();
  assert.match(voiceOrderTexts(page)[0], /Earlier reply/); assert.match(voiceOrderTexts(page)[1], /Late retry/);
  assert.equal(voiceOrderTexts(page).filter(row => row.includes(sent.input)).length, 1);
});

for (const failStart of [false, true]) test(`voice handoff has one visible bubble during ${failStart ? 'failed' : 'held'} durable start`, async t => {
  let unblock, entered, blocked = false; const enteredStart = new Promise(resolve => { entered = resolve; });
  const store = storeFixture(async (next, old) => {
    if (blocked) return;
    if ([...next.entries()].some(([key, row]) => row?.intent?.voice && row.state === 'unknown' && old.get(key)?.state === 'not_submitted')) {
      blocked = true; entered(); await new Promise(resolve => { unblock = resolve; });
      if (failStart) throw new Error('synthetic start failure');
    }
  });
  let sent;
  const page = await recordPanel(t, { show: withMedia, store,
    reply: frame => { if (frame.type === appendV2) sent = frame; return savedMedia(); },
    timeline: () => sent ? timelinePage([voiceOrderEcho(sent, '2026-12-23T00:38:00Z')]) : wire.timeline,
    media: { chatUploadBlob: async () => uploaded, chatTranscribeBlob: async () => ({ ok: true, text: 'Handoff voice' }) } });
  const env = installVoiceCapture(page); page.input.dispatchEvent(new env.Event('input')); await flush();
  page.doc.querySelector('[data-next-mic]').click(); await flush();
  page.doc.querySelector('[data-next-voice-send]').click();
  await Promise.race([enteredStart, new Promise((_, reject) => { const timer = setTimeout(() => reject(Error('start transaction did not occur')), 1000); timer.unref(); })]);
  const count = () => page.doc.querySelectorAll('.threads-history [data-next-voice-pending]').length + voiceOrderTexts(page).filter(row => row.includes('Handoff voice')).length;
  const during = count();
  unblock(); await flush(); await flush();
  assert.equal(during, 1, 'preparation remains until the actual transcript row renders');
  assert.equal(count(), 1); assert.equal(page.doc.querySelector('[data-next-voice-pending]'), null);
  if (failStart) assert.match(voiceOrderTexts(page).find(row => row.includes('Handoff voice')), /Failed/i);
  else assert.equal(page.calls(appendV2).length, 1);
});

test('a cold answered message appears only with its authorized older page', async t => {
  const store = storeFixture(), box = createThreadOutbox({ store, scope: 'a'.repeat(64), clientId: 'web-profile' });
  const intent = { type: appendV2, thread_id: threadId, request_id: 'old-answered', input: 'Old answered text' };
  const version = await box.saveDraft(threadId, intent.input);
  await box.records.persist(intent, version); await box.records.start(intent);
  await box.records.accept(intent, { type: appendV2 + '.ok', thread_id: threadId, request_id: intent.request_id, state: 'answered', dispatch_id: 'settled' });
  const neighbor = voiceOrderReply('2026-12-23T00:41:00Z', 'Newer reply');
  const page = await recordPanel(t, { store, timeline: ({after_key}) => timelinePage(after_key
    ? [voiceOrderEcho(intent, '2026-12-22T18:30:00Z')] : [neighbor], !after_key) });
  assert.equal(voiceOrderTexts(page).filter(row => row.includes(intent.input)).length, 0);
  page.button('Show earlier messages').click(); await flush();
  assert.equal(voiceOrderTexts(page).filter(row => row.includes(intent.input)).length, 1);
  assert.match(voiceOrderTexts(page)[0], /Old answered text/);
});

test('leaving a failed scoped voice take matches ordinary Chat disposal', async t => {
  let uploads = 0;
  const media = { chatUploadBlob: async () => { uploads++; return { ok: false }; },
    chatTranscribeBlob: async () => ({ ok: true, text: 'Voice to recover' }) };
  const first = await recordPanel(t, { show: withMedia, media });
  const env = installVoiceCapture(first); first.input.dispatchEvent(new env.Event('input')); await flush();
  first.doc.querySelector('[data-next-mic]').click(); await flush();
  first.doc.querySelector('[data-next-voice-send]').click(); await flush();
  assert.equal(first.doc.querySelector('.threads-history [data-next-voice-status]').textContent, 'Failed to send');
  assert.equal(uploads, 1); assert.equal(first.calls(appendV2).length, 0);
  await first.close();
  const returned = await recordPanel(t, { store: first.store, show: withMedia, media });
  assert.equal(returned.doc.querySelector('.threads-history [data-next-voice-pending]'), null);
  assert.deepEqual(await returned.box.records.list(threadId), []);
  assert.equal(returned.calls(appendV2).length, 0);
});

test('voice handoff waits for the actual row while conversation painting is held by selection', async t => {
  let finish, sent;
  const page = await recordPanel(t, { show: withMedia,
    reply: frame => { if (frame.type === appendV2) sent = frame; return savedMedia(); },
    timeline: () => sent ? timelinePage([voiceOrderEcho(sent, '2026-12-23T00:38:00Z'), ...wire.timeline.entries]) : wire.timeline,
    media: { chatUploadBlob: async () => uploaded, chatTranscribeBlob: () => new Promise(resolve => { finish = resolve; }) } });
  const env = installVoiceCapture(page); page.input.dispatchEvent(new env.Event('input')); await flush();
  page.doc.querySelector('[data-next-mic]').click(); await flush();
  page.doc.querySelector('[data-next-voice-send]').click(); await flush();
  const selection = page.doc.getSelection(), range = page.doc.createRange();
  range.selectNodeContents(page.doc.querySelector('.thread-inner [data-transcript-key]'));
  selection.removeAllRanges(); selection.addRange(range); assert.equal(selection.isCollapsed, false);
  finish({ ok: true, text: 'Selection held voice' }); await flush(); await flush();
  assert.equal((await page.box.records.list(threadId))[0].state, 'saved');
  assert.ok(page.doc.querySelector('.threads-history [data-next-voice-pending]'));
  assert.equal(voiceOrderTexts(page).filter(row => row.includes('Selection held voice')).length, 0);
  selection.removeAllRanges(); page.doc.dispatchEvent(new env.Event('selectionchange')); await flush();
  assert.equal(page.doc.querySelector('.threads-history [data-next-voice-pending]'), null);
  assert.equal(voiceOrderTexts(page).filter(row => row.includes('Selection held voice')).length, 1);
});

test('receipt-before-reload remains visible through failed latest pages, then exact echo', async t => {
  let sent, phase = 'initial', attempted = 0;
  const neighbor = voiceOrderReply('2026-12-23T00:37:00Z', 'Previous reply');
  // The service has saved the input before returning saved. No successful
  // post-receipt history response can omit it in this short ledger.
  const first = await recordPanel(t, {reply(frame) {
    if (frame.type === appendV2) { sent = frame; return savedMedia(); }
    if (frame.type === lookupV2) return {original_request_id: frame.original_request_id, ...savedMedia()};
  }, timeline() {
    if (phase === 'initial') return timelinePage([neighbor]);
    attempted++;
    throw new Error('temporary timeline transport failure');
  }});
  phase = 'offline';
  await first.send('Confirmed before failed reload');
  assert.equal(attempted, 1);
  assert.equal((await first.box.records.list(threadId))[0].state, 'saved');
  assert.equal(voiceOrderTexts(first).filter(row => row.includes(sent.input)).length, 1,
    'mounted confirmed row survives failure');
  await first.close();

  let onlineHistory = false, failedReads = 0;
  const reopened = await recordPanel(t, {store: first.store, reply(frame) {
    if (frame.type === lookupV2) return {original_request_id: frame.original_request_id, ...savedMedia()};
  }, timeline() {
    if (!onlineHistory) { failedReads++; throw new Error('temporary timeline transport failure after reload'); }
    return timelinePage([voiceOrderEcho(sent, '2026-12-23T00:38:00Z'), neighbor]);
  }});
  assert.equal(failedReads, 1);
  assert.equal((await reopened.box.records.list(threadId))[0].state, 'saved');
  const afterFailedReload = voiceOrderTexts(reopened).filter(row => row.includes(sent.input)).length;
  onlineHistory = true;
  await reopened.refresh();
  const afterSuccess = voiceOrderTexts(reopened).filter(row => row.includes(sent.input)).length;
  assert.equal(afterSuccess, 1);
  assert.equal(reopened.calls(appendV2).length, 0);
  assert.equal(afterFailedReload, 1, 'a failed later page does not retire a confirmed send');
});

test('QA probe: denied detail retires its browse title, preview and count on Back', async t => {
  let denied = false;
  const revoked = [];
  const page = await recordPanel(t, {
    select: false, onRevoke: id => revoked.push(id),
    list: { ...wire.list, threads: [{ ...wire.list.threads[0], waiting: true, status_preview: 'Previously authorized progress' }] },
    show: () => noLead,
    timeline: () => {
      if (denied) throw Object.assign(new Error('Thread unavailable'), { code: 'thread_unavailable' });
      return wire.timeline;
    }
  });
  const doc = page.doc;
  assert.equal(doc.querySelector('.threads-needs-you').textContent, 'Needs you · 1');
  assert.equal(doc.querySelector('.threads-preview').textContent, 'Previously authorized progress');
  doc.querySelector('[data-thread-id]').click();
  await flush();
  assert.ok(doc.querySelector('[data-next-message]'));
  denied = true;
  await page.refresh();
  assert.deepEqual(revoked, [threadId]);
  assert.equal(doc.querySelector('[data-next-message]'), null);
  doc.querySelector('.threads-back').click();
  await flush();
  const row = doc.querySelector('[data-thread-id]');
  assert.equal(row, null, 'denied row must be retired from browse immediately');
});

test('QA wire: malformed optional timestamp must preserve all browse rows', async t => {
  const source = require('../pentacle-chat-core/tests/fixtures/thread-list-preview-v1.json');
  const page = await recordPanel(t, { select: false, list: {...source.list,
    threads: source.list.threads.map((row, i) => i === 0 ? {...row, last_visible_at: 17} : row)
  }});
  const rows = [...page.doc.querySelectorAll('.threads-row')];
  assert.equal(rows.length, source.list.threads.length);
});

test('QA wire: malformed optional waiting/preview are omitted; legacy rows survive', async t => {
  const rows = wire.list.threads.map(({ waiting, status_preview, last_visible_at, filing, ...row }, index) =>
    index === 0 ? {...row, waiting: 'true', status_preview: {bogus: 'text'}} : row);
  const page = await recordPanel(t, { select: false, list: {...wire.list, threads: rows} });
  assert.equal(page.doc.querySelectorAll('.threads-row').length, rows.length);
  assert.equal(page.doc.querySelector('.threads-needs-you'), null);
  assert.equal(page.doc.querySelector('.threads-preview'), null);
});

test('QA control: ordinary refresh keeps confirmed rows while pending, then clears removed row and count', async t => {
  let reads = 0, deliver;
  const waiting = {...wire.list.threads[0], waiting: true, status_preview: 'Previously authorized progress'};
  const keep = {...wire.list.threads[1], waiting: false};
  const page = await recordPanel(t, { select:false, list: () => {
    if (++reads === 1) return {...wire.list, threads:[waiting, keep]};
    return new Promise(resolve => {deliver = resolve;});
  }});
  const doc = page.doc;
  Object.defineProperty(doc,'hidden',{value:false});
  assert.equal(doc.querySelector('.threads-needs-you').textContent,'Needs you · 1');
  await page.refresh();
  assert.equal(typeof deliver,'function');
  assert.equal(doc.querySelector('.threads-needs-you').textContent,'Needs you · 1');
  assert.equal(doc.querySelector('.threads-preview').textContent,'Previously authorized progress');
  deliver({...wire.list, threads:[keep]});
  await flush(); await flush();
  assert.equal(doc.querySelector('[data-thread-id="'+threadId+'"]'),null);
  assert.equal(doc.querySelector('.threads-needs-you'), null);
  assert.equal(doc.querySelector('.threads-preview'), null);
  assert.equal(doc.querySelectorAll('.threads-row').length, 1);
});

test('QA history: a new exact open question appears in mounted saved Chat on regular refresh', async t => {
  const { createQuestions } = require('../renderer/next/questions');
  let waiting=[], controller, statusReads=0, listReads=0;
  const notification={notification_id:'notice-new',producer:'agent_question.v1',state:'open',severity:'info',title:'New exact question',body:'Choose an answer.',
    actions:[{kind:'yes_no'}],question:{question_id:'q-new',producer_stream_id:'fixture:agent',response_mode:'single_choice',options:[{label:'Yes',value:'yes'}],state:'open',allow_custom:false}};
  const record={question_id:'q-new',notification_id:'notice-new',current_thread_id:threadId,state:'open',envelope:{title:notification.title}};
  const page=await recordPanel(t,{
    show:()=>({...noLead,waiting_for_operator:waiting}),
    media:{
      promptList:async()=>{listReads++; return {type:'prompt.list.ok',questions:waiting.length?[record]:[]}},
      threadQuestion:async(_ns,_id,request_id)=>{statusReads++;return {type:'prompt.status.ok',request_id,question:record}}
    },
    mount:async(host,options)=>{
      controller=createQuestions({document:host.ownerDocument, notifications:[],cc:options.cc,storage:null});
      t.after(()=>controller.dispose());
      return mountThreadPanel(host,{...options,questionController:()=>controller});
    }
  });
  await flush();await flush();
  assert.equal(page.doc.querySelector('.chat-inline-questions .next-question-card'),null);
  waiting=['q-new'];
  // Actual global question UI receives the notification through its normal public update API.
  controller.update({notifications:[notification]});
  await page.refresh();await flush();await flush();
  console.log('After new current thread question, regular poll', {listReads,statusReads,card:page.doc.querySelector('.chat-inline-questions .next-question-card')?.dataset.questionId,history:page.doc.querySelector('.threads-history')?.textContent?.slice(0,90)});
  const appearedOnPoll=page.doc.querySelector('.chat-inline-questions .next-question-card')?.dataset.questionId;
  page.button('Status').click();await flush();await flush();
  page.doc.querySelector('.thread-status-chip').click();await flush();
  const appearedAfterStatus=page.doc.querySelector('.chat-inline-questions .next-question-card')?.dataset.questionId;
  console.log('Explicit Status refresh as positive control',{appearedAfterStatus,listReads,statusReads});
  assert.equal(appearedAfterStatus,'q-new','fixture status reply and card match exactly');
  assert.equal(appearedOnPoll,'q-new','ordinary refresh must discover the question');
});

test('QA history: finished read-only Chat hides meaningless Activity while retaining event log', async t => {
  const event=threadEvent('finished',99,'Activity','2026-12-23T01:00:00Z');
  const meaningful=threadEvent('parked',98,'Thread parked','2026-12-23T00:00:00Z');
  const page=await recordPanel(t,{
    show:()=>({...noLead,state:'finished',append_protocol:undefined}),
    timeline:()=>timelinePage([event,meaningful,...wire.timeline.entries])
  });
  const history=page.doc.querySelector('.threads-history');
  assert.ok(history);
  const labels=[...history.querySelectorAll('[data-transcript-key]')].map(row=>row.textContent.trim());
  console.log('Finished read-only chat rows',labels);
  const activity=labels.some(s=>s==='Activity');
  page.doc.querySelector('.thread-status-chip').click();await flush();
  const log=page.doc.querySelector('.thread-status-content').textContent;
  assert.match(log,/Activity/);
  assert.equal(activity,false,'wordless placeholder belongs in Event log only');
});

test('QA history: mounted thread Design revocation leaves no scoped review/dashboard', async t => {
  const { createQuestions }=require('../renderer/next/questions');
  const fixture=require('../services/chat-stream-v2/tests/fixtures/typed_cards_v1.json').cards.find(c=>c.id==='review');
  let counter=0;
  const item=JSON.parse(JSON.stringify(fixture).replace(/0{64}/g,()=>String((counter++%9)+1).repeat(64)));
  item.card.design.current=true;
  const id='q-review-probe', noticeId='notice-review-probe';
  const notification={notification_id:noticeId,producer:'agent_question.v1',state:'open',severity:'info',created_at:new Date().toISOString(),title:item.title,body:item.body,actions:[{kind:'yes_no'}],
    question:{question_id:id,producer_stream_id:'fixture:agent',response_mode:item.response_mode,options:item.options,state:'open',answer:null,snoozed_until:null,allow_custom:true,card:item.card}};
  const record={question_id:id,notification_id:noticeId,current_thread_id:threadId,state:'open',envelope:{title:item.title,card:item.card}};
  let controller, shown, denied=false; const calls=[];
  const design={
    open(target,context){shown={...target,owner:{id:context.review,origin:'card'}};},
    showing(){return shown;},
    close(){shown=null;}
  };
  const page=await recordPanel(t,{
    show:()=>({...noLead,waiting_for_operator:[id]}),
    timeline:()=>{if(denied)throw Object.assign(new Error('Unavailable'),{code:'thread_unavailable'});return wire.timeline;},
    media:{
      promptList:async()=>({type:'prompt.list.ok',questions:[record]}),
      threadQuestion:async(_ns,_id,request_id)=>({type:'prompt.status.ok',request_id,question:record}),
      notificationResolve:async(...args)=>{calls.push(args);return {ok:true};}
    },
    mount:async(host,options)=>{
      controller=createQuestions({document:host.ownerDocument,notifications:[notification],cc:options.cc,design,storage:null});
      t.after(()=>controller.dispose());
      return mountThreadPanel(host,{...options,questionController:()=>controller});
    }
  });
  await flush();await flush();
  assert.equal(page.doc.querySelector('.chat-inline-questions .next-question-card')?.dataset.questionId,id);
  page.doc.querySelector('.chat-inline-questions .nq-shot').click();await flush();await flush();
  assert.equal(shown?.owner?.id,id);
  denied=true;await page.refresh();await flush();
  assert.equal(page.doc.querySelector('.chat-inline-questions .next-question-card'),null);
  assert.equal(page.doc.querySelector('.thread-inner [data-transcript-key]'),null);
  console.log('Actual mounted panel denial after opening review',{owner:shown?.owner,resolveCalls:calls.length});
  assert.equal(shown,null,'revoked thread-owned Design review remains visible');
});

test('addressed saved-thread editor uses the scoped delivery path without mounting another thread conversation', async t => {
  const dom = new JSDOM('<div id="home"><div id="address"></div><div id="voice"></div></div>');
  const namespace = 'a'.repeat(64), store = storeFixture(), calls = [];
  const scope = { namespace, connectionGeneration: '1' };
  const boundary = createThreadShellBoundary({ readScope: async () => scope });
  let shown = { ...wire.show, append_protocol: 'composite_v2', append_target: null };
  const cc = {
    threadScopeGet: async () => scope,
    threadList: async () => { assert.fail('addressing cannot open a second list'); },
    threadShow: async (_, id) => { assert.equal(id,wire.show.thread_id); return shown; },
    threadTimeline: async (_, id) => { assert.equal(id,wire.show.thread_id); return wire.timeline; },
    threadPending: async (_, id, requestId) => ({type:'thread_ledger.thread.pending.v2.ok',thread_id:id,request_id:requestId,records:[],next_key:null}),
    threadAppend: async (_, payload) => {
      calls.push(payload);
      return {type:'thread_ledger.thread.append.v2.ok',thread_id:payload.thread_id,request_id:payload.request_id,state:'saved',dispatch_id:'synthetic'};
    },
  };
  const host = dom.window.document.querySelector('#address');
  const panel = await mountThreadPanel(host,{ cc,boundary,env:dom.window,openStore:async()=>store,
    initialThreadId:wire.show.thread_id,addressedRoute:{kind:'record'},addressedVoice:dom.window.document.querySelector('#voice'),
    addressedConversation:require('../renderer/next/chat').chatFor(dom.window.document.querySelector('#voice')) });
  t.after(async()=>{ await panel.destroy(); dom.window.close(); });
  for(let i=0;i<30&&!host.querySelector('[data-next-message]');i++) await flush();
  const input=host.querySelector('[data-next-message]'); assert.ok(input);
  assert.equal(dom.window.document.querySelector('.threads-detail'),null);
  input.value='reply through saved route'; input.dispatchEvent(new dom.window.Event('input',{bubbles:true}));
  host.querySelector('[data-next-send]').click();
  for(let i=0;i<30&&!calls.length;i++) await flush();
  assert.equal(calls.length,1);
  assert.equal(calls[0].thread_id,wire.show.thread_id);
  assert.equal(calls[0].input,'reply through saved route');
  assert.equal(calls[0].type,'thread_ledger.thread.append.v2');
  for(let i=0;i<15;i++) await flush();
  shown={...shown,canonical_thread_id:'thr-'+'b'.repeat(32),merged_into:'thr-'+'b'.repeat(32)};
  input.value='preserve this'; input.dispatchEvent(new dom.window.Event('input',{bubbles:true}));
  host.querySelector('[data-next-send]').click();
  for(let i=0;i<15;i++) await flush();
  assert.equal(calls.length,1);
});

// A second tab runs its own copy of the page. Only the saved draft is shared.
function secondTab() {
  const own = id => id.includes(`${require('node:path').sep}renderer${require('node:path').sep}next`);
  const kept = Object.entries(require.cache).filter(([id]) => own(id));
  for (const [id] of kept) delete require.cache[id];
  const { mountThreadPanel: mount } = require('../renderer/next/thread_panel');
  for (const id of Object.keys(require.cache).filter(own)) delete require.cache[id];
  Object.assign(require.cache, Object.fromEntries(kept));
  assert.notEqual(mount, rawMountThreadPanel);
  return mount;
}
const typeIn = (page, text, input = page.doc.querySelector('[data-next-message]')) => {
  input.value = text; input.dispatchEvent(new page.doc.defaultView.Event('input', { bubbles: true }));
};
const box = page => page.doc.querySelector('[data-next-message]');
const backAndReopen = async page => {
  page.doc.querySelector('.threads-detail .next-chat-title').click(); await flush();
  page.doc.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
};

test('one saved draft revision is claimed once by two separate tabs and a newer edit stays', async t => {
  const store = storeFixture(), reply = () => ({ state: 'saved', dispatch_id: 'one' });
  const a = await recordPanel(t, { store, reply });
  typeIn(a, 'same words'); await flush();
  const b = await recordPanel(t, { store, reply, mount: secondTab() });
  const c = await recordPanel(t, { store, reply, mount: secondTab() });
  assert.deepEqual([a, b, c].map(page => box(page).value), ['same words', 'same words', 'same words']);
  a.button('Send').click(); b.button('Send').click(); await flush(); await flush();
  assert.equal(a.calls(appendV2).length + b.calls(appendV2).length, 1);
  assert.deepEqual([a, b].map(page => box(page).value), ['', '']);
  assert.equal((await a.box.records.list(threadId)).length, 1);
  typeIn(c, 'newer words'); await flush();
  assert.equal(await a.box.readDraft(threadId), 'newer words');
  c.button('Send').click(); await flush(); await flush();
  assert.deepEqual((await a.box.records.list(threadId)).map(row => row.intent.input), ['same words', 'newer words']);
});

test('one photo draft is claimed once by two separate tabs', async t => {
  const store = storeFixture(), options = { store, show: withMedia, reply: savedMedia, media: { chatUploadBlob: async () => uploaded } };
  const a = await recordPanel(t, options);
  await pickPhoto(a);
  // The image reference is saved with the draft once the upload has finished.
  await a.box.saveDraft(threadId, 'with a photo', undefined, [savedImage]);
  const b = await recordPanel(t, { ...options, mount: secondTab() }), c = await recordPanel(t, { ...options, mount: secondTab() });
  b.button('Send').click(); c.button('Send').click(); await flush(); await flush();
  assert.deepEqual(b.calls(appendV2).concat(c.calls(appendV2)).map(frame => [frame.input, frame.attachments]), [['with a photo', [savedImage]]]);
  assert.equal(b.doc.querySelector('.next-composer-attachment'), null);
  assert.equal(c.doc.querySelector('.next-composer-attachment'), null);
});

test('Back during a held thread send leaves one claim, the words and one later Send', async t => {
  let release, held = false;
  const page = await recordPanel(t, { reply: () => ({ state: 'saved', dispatch_id: 'one' }),
    show: () => held ? new Promise(resolve => { release = () => resolve(noLead); }) : noLead });
  typeIn(page, 'say it once'); await flush();
  held = true; page.button('Send').click(); await flush();
  assert.equal(typeof release, 'function'); const first = release; held = false;
  assert.equal(box(page).value, 'say it once', 'words stay while nothing is saved');
  await backAndReopen(page);
  assert.equal(page.doc.querySelectorAll('[data-next-message]').length, 1);
  assert.equal(page.doc.querySelectorAll('.voice-host').length, 1);
  assert.equal(box(page).value, 'say it once');
  page.button('Send').click(); await flush();
  assert.match(page.doc.querySelector('.composer-host').textContent, /A message is already sending\. Please wait\./);
  assert.equal(page.calls(appendV2).length, 0);
  first(); await flush(); await flush();
  assert.doesNotMatch(page.doc.querySelector('.composer-host').textContent, /already sending/, 'the notice ends with the abandoned send');
  assert.equal(page.calls(appendV2).length, 0); assert.equal(box(page).value, 'say it once');
  page.button('Send').click(); await flush(); await flush();
  assert.deepEqual(page.calls(appendV2).map(frame => frame.input), ['say it once']);
  assert.equal(box(page).value, ''); assert.equal(await page.box.readDraft(threadId), '');
});

test('the box keeps its words until the thread message is saved on this device', async t => {
  let commit, blocked = false; const seen = [];
  const store = storeFixture(async next => {
    if (blocked || ![...next.values()].some(row => row?.state === 'not_submitted')) return;
    blocked = true; await new Promise(resolve => { commit = resolve; });
  });
  const page = await recordPanel(t, { store, reply: () => { seen.push(box(page).value); return { state: 'saved', dispatch_id: 'one' }; } });
  await page.send('kept until saved');
  for (let i = 0; i < 20 && !commit; i++) await flush();
  assert.ok(commit); assert.equal(box(page).value, 'kept until saved'); assert.equal(page.calls(appendV2).length, 0);
  typeIn(page, 'and a newer thought');
  commit(); await flush(); await flush();
  assert.deepEqual(page.calls(appendV2).map(frame => frame.input), ['kept until saved']);
  assert.equal(box(page).value, 'and a newer thought'); assert.equal(await page.box.readDraft(threadId), 'and a newer thought');
});

test('a thread composer that cannot restore leaves no half-mounted box and the pane usable', async t => {
  const store = storeFixture(), page = await recordPanel(t, { store });
  await page.box.saveDraft(threadId, 'gone', 'missing-request');
  await backAndReopen(page);
  assert.match(page.doc.querySelector('.composer-host').textContent, /Thread draft unavailable/);
  assert.equal(page.doc.querySelectorAll('[data-next-message],.voice-host').length, 0);
  await page.box.saveDraft(threadId, 'back again');
  await backAndReopen(page);
  assert.equal(box(page).value, 'back again');
});

test('an uncertain thread send stays one request through Back, a second tab and every status read', async t => {
  let state = 'unknown';
  const store = storeFixture(), reply = frame => {
    if (frame.type === appendV2) throw new Error('receipt lost');
    if (frame.type === lookupV2) return { original_request_id: frame.original_request_id, state, ...(state !== 'unknown' && { dispatch_id: 'route' }) };
  };
  const page = await recordPanel(t, { store, reply });
  await page.send('was it saved'); await backAndReopen(page); await flush();
  const other = await recordPanel(t, { store, reply, mount: secondTab() }); await flush();
  const [original] = page.calls(appendV2);
  for (const tab of [page, other]) {
    assert.equal(tab.button('Retry'), undefined, 'uncertain is no permission to send again');
    assert.equal(tab.doc.querySelectorAll(`.slot-chat-row[data-thread-request-id="${original.request_id}"]`).length, 1);
    assert.equal(box(tab).value, '');
  }
  assert.equal(page.calls(appendV2).length + other.calls(appendV2).length, 1);
  const reads = page.calls(lookupV2).concat(other.calls(lookupV2));
  assert.ok(reads.length); for (const read of reads) assert.equal(read.original_request_id, original.request_id);
  state = 'saved'; await page.refresh(); await other.refresh();
  for (const tab of [page, other]) assert.match(tab.doc.body.textContent, /Sent/);
  assert.equal(page.calls(appendV2).length + other.calls(appendV2).length, 1);
});

test('closing and reopening the blank composer during its first Send starts one thread', async t => {
  let release, held = true;
  const store = storeFixture(async next => {
    if (!held || ![...next.values()].some(row => row?.pending)) return;
    held = false; await new Promise(resolve => { release = resolve; });
  });
  const options = { store, reply: () => ({ state: 'saved', dispatch_id: 'one' }) };
  const page = await openFirstMessage(t, options);
  await page.edit('first words'); page.button('Send').click(); await flush();
  assert.ok(release); assert.equal(page.box.value, 'first words', 'words stay until the opening is saved');
  const again = await recordPanel(t, { ...options, select: false, list: blankList });
  again.button('New thread')?.click(); await flush();
  release(); await flush(); await flush(); await flush();
  assert.equal(page.calls(startV2).length + again.calls(startV2).length, 1);
  assert.equal(again.doc.querySelector('[aria-label="First message"]')?.value ?? '', '');
});

// Work left on a device by the installed version, as that version stored it.
// The same steps run here must leave the same records, so either version can
// take over from the other.
const installedWork = process.env.PENTACLE_DEVICE_WORK || require.resolve('./fixtures/thread-device-work.json');
async function leaveWork(t) {
  let rows;
  const store = storeFixture(async next => { rows = next; }), offline = page => Object.defineProperty(page.doc.defaultView.navigator, 'onLine', { value: false });
  const media = { chatUploadBlob: async () => uploaded, chatTranscribeBlob: async () => ({ ok: true, text: 'Spoken words' }) };
  const page = await recordPanel(t, { store, show: withMedia, media, reply(frame) { if (frame.type === appendV2) throw new Error('receipt lost'); } });
  await page.send('Lost receipt');
  await pickPhoto(page); await page.send('Photo with a lost receipt');
  offline(page);
  await page.send('Not sent yet');
  installVoiceCapture(page); page.input.dispatchEvent(new page.doc.defaultView.Event('input')); await flush();
  page.doc.querySelector('[data-next-mic]').click(); await flush();
  page.doc.querySelector('[data-next-voice-send]').click(); await flush(); await flush();
  await page.close();
  await page.box.saveDraft(threadId, 'Still writing', undefined, [savedImage]);
  const first = await openFirstMessage(t, { store, list: mediaList, media });
  offline(first); await first.edit('A new thread'); await pickPhoto(first);
  first.button('Send').click(); await flush(); await flush();
  await first.close();
  return [...rows].filter(([, value]) => value != null);
}
// A pick no longer saves the words, so today's revisions are lower than the installed ones: only their order must agree.
const byOrder = rows => {
  const claim = /^(\[.*"draft-claim",.*,)(\d+)\]$/;
  const used = [...new Set(rows.flatMap(([key, value]) => [claim.exec(key)?.[2], value.version]).filter(Boolean).map(Number))].sort((a, b) => a - b);
  const rank = revision => used.indexOf(Number(revision)) + 1;
  return rows.map(([key, value]) => [key.replace(claim, (_, start, revision) => `${start}${rank(revision)}]`),
    value.version ? { ...value, version: rank(value.version) } : value]);
};
const shapes = rows => {
  const ids = new Map(), id = value => { if (!ids.has(value)) ids.set(value, 'id-' + ids.size); return ids.get(value); };
  return JSON.parse(JSON.stringify(byOrder(rows)).replace(/[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}/g, id)
    .replace(/"happenedAt":"[^"]*"/g, '"happenedAt":"time"').replace(/"duration_s":[0-9.]+/g, '"duration_s":1'));
};
test('an upgrade or rollback finds every unsent word, photo, recording and lost receipt', async t => {
  const written = await leaveWork(t);
  if (process.env.PENTACLE_DEVICE_WORK_OUT) require('node:fs').writeFileSync(process.env.PENTACLE_DEVICE_WORK_OUT, JSON.stringify(written, null, 1) + '\n');
  const left = JSON.parse(require('node:fs').readFileSync(installedWork, 'utf8'));
  assert.deepEqual(shapes(written), shapes(left), 'both versions keep the same records');
  const store = storeFixture();
  await store.transact(async tx => { for (const [key, value] of left) await tx.put(key, value); });
  const reply = frame => frame.type === lookupV2 ? { original_request_id: frame.original_request_id, state: 'unknown' } : savedMedia();
  const page = await recordPanel(t, { store, show: withMedia, reply }); await flush();
  assert.equal(box(page).value, 'Still writing');
  assert.equal(page.doc.querySelectorAll('.next-composer-attachment').length, 1);
  const saved = await page.box.records.list(threadId);
  assert.deepEqual(saved.map(row => [row.intent.input, row.state, !!row.intent.attachments, !!row.intent.voice]), [
    ['Lost receipt', 'unknown', false, false], ['Photo with a lost receipt', 'unknown', true, false],
    ['Not sent yet', 'not_submitted', false, false], ['Spoken words', 'not_submitted', false, true]]);
  const row = item => page.doc.querySelector(`.slot-chat-row[data-thread-request-id="${item.intent.request_id}"]`);
  assert.deepEqual(saved.map(item => !!row(item).querySelector('.slot-chat-send-retry')), [false, false, true, true]);
  assert.equal(page.calls(appendV2).length, 0, 'nothing is sent by opening the new version');
  assert.deepEqual([...new Set(page.calls(lookupV2).map(frame => frame.original_request_id))].sort(), saved.slice(0, 2).map(item => item.intent.request_id).sort());
  for (const item of saved.slice(2)) { row(item).querySelector('.slot-chat-send-retry').click(); await flush(); await flush(); }
  assert.deepEqual(page.calls(appendV2), saved.slice(2).map(item => item.intent));
  page.button('Send').click(); await flush(); await flush();
  assert.deepEqual(page.calls(appendV2).slice(2).map(frame => [frame.input, frame.attachments]), [['Still writing', [savedImage]]]);
  assert.equal(box(page).value, '');
  await page.close();
  const list = await recordPanel(t, { store, list: mediaList, select: false, reply: savedMedia });
  assert.equal(list.calls(startV2).length, 0);
  list.button('Retry').click(); await flush();
  assert.deepEqual(list.calls(startV2).map(frame => [frame.input, frame.attachments]), [['A new thread', [savedImage]]]);
});

// Saved threads and first messages with pictures that are read when the test says so.
let photoPages = 0;
async function photoPage(t, mode, options = {}) {
  const images = new Map(); let last;
  const data = { show: withMedia, reply: savedMedia, namespace: (++photoPages).toString(16).padStart(64, '0'), store: storeFixture(),
    media: { chatUploadBlob: async payload => photoBlob(payload) }, ...(mode === 'first' && { select: false, list: mediaList }), ...options };
  const rest = async () => { for (let i = 0; i < 12; i++) await flush(); };
  let mounted;
  const mount = (host, on) => { mounted = { host, on }; return mounted.panel = mountThreadPanel(host, on); };
  async function open() {
    const page = await recordPanel(t, { ...data, mount }), env = page.doc.defaultView;
    env.URL.createObjectURL = file => { last = file.name; return 'blob:' + last; };
    env.URL.revokeObjectURL = () => {};
    env.FileReader = class { readAsDataURL(file) { this.result = 'data:,' + Buffer.from(file.name.padEnd(8)).toString('base64'); queueMicrotask(() => this.onload()); } };
    env.Image = class { naturalWidth = 12; naturalHeight = 10; set src(url) { images.set(url.slice(5), this); } };
    page.button('New thread')?.click(); await rest();
    return page;
  }
  return { open, rest,
    // The page stays open, only the panel closes and opens again.
    async leave() { await (await mounted.panel).destroy(); await rest(); },
    async comeBack(page, host = mounted.host) {
      const { on } = mounted;
      const back = await mountThreadPanel(host, { ...on, boundary: createThreadShellBoundary({ readScope: on.cc.threadScopeGet }) });
      if (host === mounted.host) mounted.panel = back;
      t.after(() => back.destroy());
      if (mode !== 'first') host.querySelector('[aria-label="Open Existing"]').click();
      await rest();
    },
    async pick(page, ...names) {
      const env = page.doc.defaultView, picker = page.doc.querySelector('[data-next-file-input]');
      Object.defineProperty(picker, 'files', { configurable: true, value: names.map(name => new env.File([name.padEnd(8)], name, { type: 'image/png' })) });
      picker.dispatchEvent(new env.Event('change')); await rest();
    },
    async ready(name) { assert.ok(images.has(name), name + ' is being read'); images.get(name).onload(); await rest(); },
    async send(page) { page.doc.querySelector('[data-next-send]').click(); await rest(); },
    names: page => [...page.doc.querySelectorAll('.next-composer-attachment-name')].map(node => node.textContent),
    sent: page => page.calls(mode === 'first' ? startV2 : appendV2)
      .map(frame => [frame.input, ...(frame.attachments ?? []).map(image => Buffer.from(image.key.slice(-16), 'hex').toString().trim())]) };
}
// The synthetic key spells the picture's name, so a sent message names its pictures.
const photoBlob = ({ dataBase64 }) => ({ ok: true, blob_sha: Buffer.from(dataBase64, 'base64').toString('hex').padStart(64, '0') });

for (const mode of ['current', 'first']) {
  test(`${mode}: a picture picked while the message is being stored belongs to the next one`, async t => {
    let hold, storing = false;
    const store = storeFixture(async next => {
      if (hold && [...next.values()].some(row => row?.pending || row?.state === 'not_submitted')) { storing = true; await hold; }
    });
    const by = await photoPage(t, mode, { store }), page = await by.open();
    typeIn(page, 'first words'); await by.pick(page, 'a.png'); await by.ready('a.png');
    let stored; hold = new Promise(resolve => { stored = resolve; });
    await by.send(page); assert.ok(storing);
    await by.pick(page, 'b.png');
    hold = null; stored(); await by.rest(); await by.ready('b.png');
    assert.deepEqual([by.sent(page), by.names(page), box(page).value], [[['first words', 'a.png']], ['b.png'], '']);
    await by.send(page);
    assert.deepEqual(by.sent(page), [['first words', 'a.png'], ['', 'b.png']]);
  });

  test(`${mode}: a picture picked during the upload does not stop the message and belongs to the next one`, async t => {
    let finish;
    const by = await photoPage(t, mode, { media: { chatUploadBlob: payload => finish ? photoBlob(payload)
      : new Promise(resolve => { finish = () => resolve(photoBlob(payload)); }) } }), page = await by.open();
    typeIn(page, 'first words'); await by.pick(page, 'a.png'); await by.ready('a.png');
    await by.send(page); assert.ok(finish);
    await by.pick(page, 'b.png'); await by.ready('b.png'); finish(); await by.rest();
    assert.deepEqual([by.sent(page), by.names(page), box(page).value], [[['first words', 'a.png']], ['b.png'], '']);
    await by.send(page);
    assert.deepEqual(by.sent(page), [['first words', 'a.png'], ['', 'b.png']]);
  });

  test(`${mode}: two pictures picked one after the other both arrive in order`, async t => {
    const by = await photoPage(t, mode), page = await by.open();
    await by.pick(page, 'a.png'); await by.pick(page, 'b.png');
    await by.ready('b.png'); await by.ready('a.png');
    assert.deepEqual(by.names(page), ['a.png', 'b.png']);
    await by.send(page);
    assert.deepEqual(by.sent(page), [['', 'a.png', 'b.png']]);
  });

  test(`${mode}: a picture still being read when the box is left is there again`, async t => {
    const by = await photoPage(t, mode), page = await by.open();
    typeIn(page, 'later'); await by.pick(page, 'a.png');
    await by.leave(); await by.ready('a.png'); await by.comeBack(page);
    assert.deepEqual([box(page).value, by.names(page)], ['later', ['a.png']]);
    await by.send(page);
    assert.deepEqual(by.sent(page), [['later', 'a.png']]);
  });
}

for (const mode of ['current', 'first']) {
  test(`${mode}: a picture is still there after leaving, also during its upload, and can then be removed or sent`, async t => {
    let finish;
    const by = await photoPage(t, mode, { media: { chatUploadBlob: payload => finish ? photoBlob(payload)
      : new Promise(resolve => { finish = () => resolve(photoBlob(payload)); }) } }), page = await by.open();
    typeIn(page, 'later'); await by.pick(page, 'a.png'); await by.ready('a.png');
    await by.pick(page, 'b.png'); await by.ready('b.png');
    await by.leave(); await by.comeBack(page);
    assert.deepEqual(by.names(page), ['a.png', 'b.png']);
    page.doc.querySelector('[data-next-remove-attachment]').click(); await by.rest();
    await by.send(page); assert.ok(finish);
    await by.leave(); finish(); await by.rest(); await by.comeBack(page);
    assert.deepEqual([by.sent(page), box(page).value, by.names(page)], [[], 'later', ['b.png']]);
    await by.send(page);
    assert.deepEqual([by.sent(page), box(page).value, by.names(page)], [[['later', 'b.png']], '', []]);
    await by.leave(); await by.comeBack(page);
    assert.deepEqual(by.names(page), [], 'a sent picture does not come back');
  });
}

test('two boxes of one saved thread show the same pictures, and a sent one leaves both', async t => {
  const by = await photoPage(t, 'current'), page = await by.open();
  const second = page.doc.createElement('div'); page.doc.body.append(second);
  await by.comeBack(page, second);
  const names = host => [...host.querySelectorAll('.next-composer-attachment-name')].map(node => node.textContent);
  const first = page.doc.querySelector('#host');
  await by.pick(page, 'a.png'); await by.ready('a.png');
  assert.deepEqual([names(first), names(second)], [['a.png'], ['a.png']]);
  second.querySelector('[data-next-send]').click(); await by.rest();
  assert.deepEqual([by.sent(page), names(first), names(second)], [[['', 'a.png']], [], []]);
});

// `after` runs once a message is stored, before the page learns of it.
function storeWithEnd(after) {
  const store = storeFixture(), transact = store.transact.bind(store);
  store.transact = async work => {
    let stored = false;
    const result = await transact(tx => work({ get: tx.get, put: (key, value) => { stored ||= !!value?.pending || value?.state === 'not_submitted'; return tx.put(key, value); } }));
    if (stored) await after();
    return result;
  };
  return store;
}

for (const mode of ['current', 'first']) {
  test(`${mode}: a picture whose message was stored just before the box was left is not offered again`, async t => {
    let hold = null, storing = false;
    const by = await photoPage(t, mode, { store: storeWithEnd(async () => { storing = true; await hold; }) }), page = await by.open();
    typeIn(page, 'once'); await by.pick(page, 'a.png'); await by.ready('a.png');
    let end; hold = new Promise(resolve => { end = resolve; });
    await by.send(page); assert.ok(storing);
    await by.leave(); hold = null; end(); await by.rest();
    assert.deepEqual(by.sent(page), []);
    await by.comeBack(page);
    assert.deepEqual([box(page)?.value ?? '', by.names(page)], ['', []]);
    assert.equal([...page.doc.querySelectorAll('.slot-chat-send-retry, .threads-compose-note')].length > 0, true, 'the stored message is still there');
  });
}

test('a picture-only Send from a second box does not replace the words of the first', async t => {
  const by = await photoPage(t, 'current'), page = await by.open();
  const second = page.doc.createElement('div'); page.doc.body.append(second);
  await by.comeBack(page, second);
  typeIn(page, 'words of the first box'); await by.pick(page, 'a.png'); await by.ready('a.png');
  const send = async () => { second.querySelector('[data-next-send]').click(); await by.rest(); };
  await send();
  assert.deepEqual([by.sent(page), second.querySelector('[data-next-message]').value, second.querySelector('[role=alert]').textContent],
    [[], 'words of the first box', 'Draft changed. Check your message and send again.']);
  await send();
  assert.deepEqual(by.sent(page), [['words of the first box', 'a.png']]);
});

test('a second box that stays open does not send a picture whose message is already stored', async t => {
  let hold = null, storing = false;
  const by = await photoPage(t, 'current', { store: storeWithEnd(async () => { storing = true; await hold; }) }), page = await by.open();
  const second = page.doc.createElement('div'); page.doc.body.append(second);
  await by.comeBack(page, second);
  await by.pick(page, 'a.png'); await by.ready('a.png');
  let end; hold = new Promise(resolve => { end = resolve; });
  await by.send(page); assert.ok(storing);
  await by.leave(); hold = null; end(); await by.rest();
  second.querySelector('[data-next-send]').click(); await by.rest();
  assert.deepEqual([by.sent(page), by.names(page)], [[], []]);
});

test('two equal pictures stay two after a refusal and going back', async t => {
  let refuse = true;
  const by = await photoPage(t, 'current', { reply(frame) {
    if (frame.type !== appendV2 || !refuse) return savedMedia();
    refuse = false;
    throw { type: appendV2 + '.error', thread_id: threadId, request_id: frame.request_id, error_code: 'attachment_missing' };
  } }), page = await by.open();
  await by.pick(page, 'a.png'); await by.ready('a.png'); await by.pick(page, 'a.png'); await by.ready('a.png'); await by.send(page);
  page.button('Resume').click(); await by.rest();
  await by.leave(); await by.comeBack(page);
  assert.equal(by.names(page).length, 2);
  page.doc.querySelector('[data-next-remove-attachment]').click(); await by.rest();
  assert.equal(by.names(page).length, 1);
  await by.send(page);
  assert.deepEqual(by.sent(page), [['', 'a.png', 'a.png'], ['', 'a.png']]);
});

test('a message that was stored although the store failed takes only its own picture', async t => {
  let lose = false;
  const store = storeWithEnd(() => { if (lose) { lose = false; throw new Error('synthetic failure after the commit'); } });
  const by = await photoPage(t, 'current', { store }), page = await by.open();
  typeIn(page, 'once'); await by.pick(page, 'a.png'); await by.ready('a.png');
  lose = true; await by.send(page);
  assert.deepEqual([lose, by.sent(page), box(page).value, by.names(page)], [false, [], '', []]);
  await by.pick(page, 'a.png'); await by.ready('a.png');
  assert.deepEqual(by.names(page), ['a.png'], 'picked again, it is another picture');
  await by.send(page);
  assert.deepEqual(by.sent(page), [['', 'a.png']]);
});

test('a refused message that is resumed with one more picture is a new message with both', async t => {
  let refuse = true;
  const by = await photoPage(t, 'current', { reply(frame) {
    if (frame.type !== appendV2 || !refuse) return savedMedia();
    refuse = false;
    throw { type: appendV2 + '.error', thread_id: threadId, request_id: frame.request_id, error_code: 'attachment_missing' };
  } }), page = await by.open();
  typeIn(page, 'again'); await by.pick(page, 'a.png'); await by.ready('a.png'); await by.send(page);
  page.button('Resume').click(); await by.rest();
  await by.pick(page, 'b.png'); await by.ready('b.png'); await by.send(page);
  assert.deepEqual(by.sent(page), [['again', 'a.png'], ['again', 'a.png', 'b.png']]);
  assert.equal(new Set(page.calls(appendV2).map(frame => frame.request_id)).size, 2);
});

for (const subject_kind of ['direct_message', 'direct_reply']) for (const outdated of [true, false]) {
  test(`Status direct source ${subject_kind} ${outdated ? 'becomes compact during the jump' : 'is unavailable on an older peer'}`, async t => {
    const source = { subject_kind, subject_stream: 'example:first', subject_id: '42', happened_at: '2026-12-20T03:00:01Z' };
    const preview = { ...source, entry_kind: subject_kind, author: subject_kind === 'direct_message' ? 'operator' : source.subject_stream,
      source_missing: false, detail: '', pointer: {}, opening_words: 'Short opening' };
    const saved_at = '2026-12-20T03:00:04Z';
    const decisions = [{ sequence: 1, kind: 'decision', active: true, saved_at, choice: 'Keep a sample',
      reason: 'Check the colour', source: outdated ? { ...source, full_text: true } : source }];
    const page = await recordPanel(t, {
      timeline(frame) {
        if (frame.anchor_key) return { ...timelinePage([outdated
          ? { ...preview, full_text: true, text: 'Short opening with an earlier ending.' } : preview]), request_id: frame.request_id };
        return timelinePage(frame.after_key ? [preview] : wire.timeline.entries.slice(0, 2), !frame.after_key);
      },
      reply: frame => frame.type === 'thread_ledger.thread.status' ? {
        current: { objective: null, checks: [], decisions, progress: null }, events: decisions, next_before: null,
        freshness: { objective_present: false, last_visible_save_at: saved_at, progress_at: null, operator_messages_since_save: 0 },
      } : {},
    });
    const { doc } = page, env = doc.defaultView;
    env.requestAnimationFrame = fn => { fn(); return 1; };
    env.HTMLElement.prototype.getBoundingClientRect = function () {
      return this.matches('.threads-history,[data-transcript-key]') ? { top: 0, bottom: 100, height: 100, width: 100 }
        : { top: 0, bottom: 0, height: 0, width: 0 };
    };
    page.button('Status').click(); await flush();
    const record = doc.querySelector('[data-summary-row="record:1"]');
    record.querySelector('.thread-status-event-copy').click();
    const calls = () => page.calls('thread_ledger.timeline');
    assert.equal(calls().filter(frame => frame.anchor_key).length, 0);
    doc.querySelector('[data-summary-row="record:1"] .thread-status-link').click(); await flush(); await flush();
    assert.deepEqual(calls().filter(frame => frame.anchor_key).map(frame => frame.anchor_key), [
      [source.happened_at, source.subject_id, source.subject_kind, source.subject_stream],
    ]);
    assert.equal(calls().filter(frame => frame.after_key).length, outdated ? 1 : 0);
    if (outdated) assert.match(doc.querySelector('.threads-history').textContent, /Short opening/);
    assert.doesNotMatch(doc.body.textContent, /earlier ending/);
    assert.equal(doc.querySelectorAll('.thread-source-highlight').length, 0);
    assert.match(doc.querySelector('.thread-status-panel').textContent, /Source unavailable/);
    assert.match(doc.querySelector('.thread-status-panel').textContent, /Check the colour/);
  });
}

for (const combined of [false, true]) {
  test(`Status opens the live Chat source first in ${combined ? 'a combined' : 'an ordinary'} thread`, async t => {
    const saved_at = '2026-12-20T03:00:04Z';
    const source = { subject_kind: 'direct_message', subject_stream: originalChat.stream_id,
      subject_id: 'chat-input', happened_at: '2026-12-20T03:00:02Z' };
    const other = { ...source, subject_stream: 'fixture:older', happened_at: '2026-12-20T03:00:01Z' };
    const compact = key => ({ ...key, entry_kind: key.subject_kind, author: 'operator', source_missing: false,
      detail: '', pointer: {}, opening_words: 'Short ledger entry' });
    const fact = (sequence, ref) => ({ sequence, kind: 'decision', active: true, saved_at,
      choice: 'Keep sample ' + sequence, reason: 'Check the colour', source: combined ? { ...ref, full_text: false } : ref });
    const decisions = combined ? [fact(2, source), fact(1, other)] : [fact(2, source)];
    const jumps = [];
    let binding;
    const page = await recordPanel(t, {
      mount: (host, options) => mountThreadPanel(host, { ...options,
        onBinding: (_id, chat) => { binding = chat; },
        async jumpNativeSource(id, key, _control, valid) {
          if (!valid() || key.subject_stream !== binding?.stream_id) return false;
          jumps.push([id, key.subject_stream, key.subject_id]); return true;
        },
      }),
      show: () => ({ ...wire.show, lead: originalChat, chat: originalChat, append_target: null }),
      timeline: () => timelinePage((combined ? [source, other] : [source]).map(compact)),
      reply: frame => frame.type === 'thread_ledger.thread.status' ? {
        current: { objective: null, checks: [], decisions, progress: null }, events: decisions, next_before: null,
        freshness: { objective_present: false, last_visible_save_at: saved_at, progress_at: null, operator_messages_since_save: 0 },
      } : {},
    });
    assert.equal(binding.stream_id, originalChat.stream_id);
    page.button('Status').click(); await flush();
    const open = sequence => {
      const row = page.doc.querySelector(`[data-summary-row="record:${sequence}"]`);
      row.querySelector('.thread-status-event-copy').click();
      return page.doc.querySelector(`[data-summary-row="record:${sequence}"] .thread-status-link`);
    };
    if (combined) assert.equal(open(1), null);
    const link = open(2);
    assert.ok(link, 'the native Chat still owns this source');
    link.click(); await flush();
    assert.deepEqual(jumps, [[threadId, source.subject_stream, source.subject_id]]);
    assert.equal(page.calls('thread_ledger.timeline').filter(frame => frame.anchor_key).length, 0);
  });
}

// Status pages toward a source only on proof of older rows. A kept cursor alone proves nothing.
for (const boundary of ['more', 'end', 'unknown']) {
  test(`Status source paging ${boundary === 'more' ? 'finds a target arriving on the final page'
    : boundary === 'end' ? 'reads nothing past the end although the cursor is retained'
      : 'reads nothing older while the boundary is unknown'}`, async t => {
    const source = { subject_kind: 'direct_message', subject_stream: 'example:first', subject_id: 'request-a',
      happened_at: '2026-12-20T03:00:01Z' };
    const words = 'Read the entire plan. Keep the final copy.';
    const row = { ...source, entry_kind: 'direct_message', author: 'operator', source_missing: false, detail: '', pointer: {},
      opening_words: 'Read the entire plan.', full_text: true, text: words };
    const saved_at = '2026-12-20T03:00:04Z';
    const decisions = [{ sequence: 1, kind: 'decision', active: true, saved_at, choice: 'Keep a copy',
      source: { ...source, full_text: true } }];
    const first = timelinePage(wire.timeline.entries.slice(0, 2), boundary === 'more');
    const page = await recordPanel(t, {
      timeline(frame) {
        if (frame.anchor_key) return { ...timelinePage([row]), request_id: frame.request_id };
        if (frame.after_key) return timelinePage([row]);
        return boundary === 'unknown' ? { ...first, complete: false } : first;
      },
      reply: frame => frame.type === 'thread_ledger.thread.status' ? {
        current: { objective: null, checks: [], decisions, progress: null }, events: decisions, next_before: null,
        freshness: { objective_present: false, last_visible_save_at: saved_at, progress_at: null, operator_messages_since_save: 0 },
      } : {},
    });
    const { doc } = page, env = doc.defaultView;
    env.requestAnimationFrame = fn => { fn(); return 1; };
    env.HTMLElement.prototype.getBoundingClientRect = function () {
      return this.matches('.threads-history,[data-transcript-key]') ? { top: 0, bottom: 100, height: 100, width: 100 }
        : { top: 0, bottom: 0, height: 0, width: 0 };
    };
    assert.ok(!doc.querySelector('.threads-history').textContent.includes(words));
    page.button('Status').click(); await flush();
    doc.querySelector('[data-summary-row="record:1"] .thread-status-event-copy').click();
    doc.querySelector('[data-summary-row="record:1"] .thread-status-link').click(); await flush(); await flush();
    const calls = page.calls('thread_ledger.timeline');
    assert.deepEqual(calls.filter(frame => frame.anchor_key).map(frame => frame.anchor_key), [
      [source.happened_at, source.subject_id, source.subject_kind, source.subject_stream],
    ]);
    assert.deepEqual(calls.filter(frame => frame.after_key).map(frame => frame.after_key),
      boundary === 'more' ? [first.next_key] : []);
    if (boundary === 'more') assert.ok(doc.querySelector('.thread-source-highlight').textContent.includes(words));
    else {
      assert.equal(doc.querySelectorAll('.thread-source-highlight').length, 0);
      assert.match(doc.querySelector('.thread-status-panel').textContent, /Source unavailable/);
    }
  });
}
