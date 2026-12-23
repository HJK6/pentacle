'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountThreadPanel } = require('../renderer/next/thread_panel');
const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const { createThreadRpc } = require('../server/thread_rpc');
const singleton = require('../main/chat_stream_client');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

function storeFixture(beforeCommit = async () => {}) {
  const data = new Map(); let tail = Promise.resolve();
  return { transact(fn) { const work = tail.then(async () => { const next = new Map([...data].map(([k, v]) => [k, structuredClone(v)]));
    const value = await fn({ get: async key => next.get(key), put: async (key, item) => next.set(key, structuredClone(item)) });
    await beforeCommit(next, data);
    data.clear(); for (const [key, item] of next) data.set(key, item); return value; }); tail = work.catch(() => {}); return work; }, close() {} };
}
const flush = () => new Promise(resolve => setImmediate(resolve));

function refreshTimers(env) {
  let sequence = 0;
  const pending = new Map(), cancelled = [];
  env.setTimeout = callback => { const id = ++sequence; pending.set(id, callback); return id; };
  env.clearTimeout = id => { if (pending.has(id)) cancelled.push(pending.get(id)); pending.delete(id); };
  return { pending, cancelled, runNext() {
    const [id, callback] = pending.entries().next().value || [];
    assert.equal(typeof callback, 'function', 'an active timer was scheduled');
    pending.delete(id); callback();
  } };
}

function reviewHarness({ namespace, store = storeFixture(), show, append, timeline } = {}) {
  const dom = new JSDOM('<div id="host"></div>'), sent = [];
  const boundary = createThreadShellBoundary({ readScope: async () => ({ namespace, connectionGeneration: '1' }) });
  const cc = { async threadScopeGet() { return { namespace, connectionGeneration: '1' }; },
    async threadList() { return wire.list; }, async threadShow(_scope, id) { return show ? show(id) : wire.show; },
    async threadTimeline(_scope, id, cursor) { return timeline ? timeline(id, cursor) : wire.timeline; },
    async threadAppend(_scope, payload) { sent.push(payload); return append ? append(payload) : {
      type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id, request_id: payload.request_id,
      state: 'admitted', dispatch_id: 'dispatch' }; },
    async threadStatus(_scope, id, original, request) { return { type: 'thread_ledger.thread.append.status.ok',
      thread_id: id, original_request_id: original, request_id: request, state: 'unknown' }; } };
  const options = { cc, boundary, env: dom.window, openStore: async () => store,
    transcriptView: { renderTranscriptTimelineHtml: () => '' } };
  return { dom, sent, store, cc, options };
}
async function openReview(x) {
  const panel = await mountThreadPanel(x.dom.window.document.querySelector('#host'), x.options);
  x.dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush(); await flush();
  return { panel, input: x.dom.window.document.querySelector('[data-next-message]'),
    send: [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Send') };
}

test('review: valid lead A changing to valid B must not redirect Send', async t => {
  let count = 0; const changed = { ...wire.show, append_target: { stream_id: 'lead-b', generation: 'gen-b' },
    lead: { stream_id: 'lead-b', generation: 'gen-b' } };
  const x = reviewHarness({ namespace: '1'.repeat(64), show: () => ++count === 1 ? wire.show : changed });
  const { panel, input, send } = await openReview(x); t.after(async () => { await panel.destroy(); x.dom.window.close(); });
  input.value = 'stay with A'; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true })); send.click();
  await flush(); await flush(); await flush();
  assert.equal(x.sent.length, 0, 'a new eligible lead cannot silently replace the selected destination');
  assert.equal(input.value, 'stay with A');
});

test('review: silent lost acknowledgement must not block a distinct new input', async t => {
  let release; const x = reviewHarness({ namespace: '2'.repeat(64), append: payload => payload.input === 'first'
    ? new Promise(resolve => { release = () => resolve({ type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id,
      request_id: payload.request_id, state: 'answered', dispatch_id: 'first-dispatch' }); })
    : Promise.resolve({ type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id,
      request_id: payload.request_id, state: 'admitted', dispatch_id: 'second-dispatch' }) });
  const { panel, input, send } = await openReview(x); t.after(async () => { release?.({}); await panel.destroy(); x.dom.window.close(); });
  input.value = 'first'; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true })); send.click(); await flush(); await flush();
  assert.equal(x.sent.length, 1); input.value = 'second'; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true }));
  await flush(); assert.equal(send.disabled, false, 'pending acknowledgement must not lock a new edit');
  send.click(); await flush(); await flush(); assert.equal(x.sent.length, 2);
  assert.notEqual(x.sent[0].request_id, x.sent[1].request_id); release(); await flush(); await flush();
  assert.equal(x.sent.length, 2, 'a late original response never triggers resend');
});

test('review: an aborted intent commit reports storage failure and retains a retryable draft', async t => {
  const store = storeFixture(async next => { if ([...next.values()].some(value => value?.intent)) throw new Error('injected intent quota'); });
  const x = reviewHarness({ namespace: '3'.repeat(64), store });
  const { panel, input, send } = await openReview(x); t.after(async () => { await panel.destroy(); x.dom.window.close(); });
  input.value = 'unsent'; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true })); send.click();
  await flush(); await flush(); await flush(); assert.equal(x.sent.length, 0); assert.equal(input.value, 'unsent');
  assert.equal(send.disabled, false, 'a known pre-transport failure permits a new explicit attempt');
  assert.match(x.dom.window.document.querySelector('[aria-live="polite"]').textContent, /sav|storage/i);
});

test('review: delayed first acknowledgement cannot erase a newer draft from another tab', async t => {
  let release; const store = storeFixture(), namespace = '4'.repeat(64);
  const a = reviewHarness({ namespace, store, append: payload => new Promise(resolve => { release = () => resolve({
    type: 'thread_ledger.thread.append.v1.ok', thread_id: payload.thread_id, request_id: payload.request_id,
    state: 'admitted', dispatch_id: 'dispatch' }); }) });
  const b = reviewHarness({ namespace, store });
  const first = await openReview(a), second = await openReview(b);
  t.after(async () => { release?.(); await first.panel.destroy(); await second.panel.destroy(); a.dom.window.close(); b.dom.window.close(); });
  first.input.value = 'sent A'; first.input.dispatchEvent(new a.dom.window.Event('input', { bubbles: true })); first.send.click();
  await flush(); await flush(); assert.equal(typeof release, 'function');
  second.input.value = 'newer B'; second.input.dispatchEvent(new b.dom.window.Event('input', { bubbles: true })); await flush(); await flush();
  release(); await flush(); await flush(); await flush();
  const box = createThreadOutbox({ store, scope: namespace, clientId: 'web-profile' });
  assert.equal(await box.readDraft(wire.show.thread_id), 'newer B');
});

test('review: late superseded A show must not tear down a valid B selection', async t => {
  const namespace = '5'.repeat(64), b = 'thread-b', sender = {}; let releaseA;
  const x = reviewHarness({ namespace });
  const listB = { ...wire.list.threads[0], thread_id: b, canonical_thread_id: b, title: 'B' };
  const showB = { ...wire.show, thread_id: b, canonical_thread_id: b, title: 'B' };
  x.cc.threadList = async () => ({ ...wire.list, threads: [wire.list.threads[0], listB] });
  const client = { _ws: {}, sendCommand(payload, _prefix, options) { options.beforeSend();
    return payload.thread_id === wire.show.thread_id ? new Promise(resolve => { releaseA = resolve; }) : Promise.resolve(showB); } };
  const rpc = createThreadRpc({ client, authority: { isCurrent: (candidate, value) => candidate === sender && value === namespace } });
  x.cc.threadShow = (scope, id) => rpc.show({ sender }, scope, id);
  const panel = await mountThreadPanel(x.dom.window.document.querySelector('#host'), x.options);
  t.after(async () => { releaseA?.(wire.show); await panel.destroy(); x.dom.window.close(); });
  x.dom.window.document.querySelector('[aria-label="Open Existing"]').click(); await flush();
  assert.equal(typeof releaseA, 'function'); x.dom.window.document.querySelector('.threads-back').click();
  x.dom.window.document.querySelector('[aria-label="Open B"]').click(); await flush(); await flush();
  releaseA(wire.show); await flush(); await flush();
  assert.equal(x.options.boundary.current().scope, namespace, 'stale A is not an authorization loss');
  assert.equal(x.dom.window.document.querySelector('.next-chat-title span').textContent, 'B');
});

test('review: an active thread receives a passive external arrival without a click', async t => {
  const empty = { type: 'thread_ledger.timeline.ok', entries: [], next_key: null };
  let latest = empty, reads = 0;
  const x = reviewHarness({ namespace: '6'.repeat(64), timeline: () => { reads++; return latest; } });
  const timers = refreshTimers(x.dom.window);
  x.options.transcriptView = { renderTranscriptTimelineHtml({ transcriptItems }) { return transcriptItems.map(item =>
    `<div data-transcript-key='${JSON.stringify(['', item.id])}'>${item.text}</div>`).join(''); } };
  const { panel } = await openReview(x); t.after(async () => { await panel.destroy(); x.dom.window.close(); });
  const entry = { ...wire.timeline.entries[1], subject_id: 'phone-request', request_id: 'phone-request',
    text: 'Phone arrival', opening_words: 'Phone arrival' };
  latest = { type: 'thread_ledger.timeline.ok', entries: [entry],
    next_key: [entry.happened_at, entry.subject_id, entry.subject_kind, entry.subject_stream] };
  assert.ok(timers.cancelled.length, 'selecting a thread cancels the browse poll');
  const before = reads;
  for (const callback of timers.cancelled) callback();
  await flush(); assert.equal(reads, before, 'a late cancelled browse timer cannot replace the active thread poll');
  timers.runNext(); await flush(); await flush();
  assert.ok(reads >= 2); assert.match(x.dom.window.document.querySelector('.threads-history').textContent, /Phone arrival/);
  assert.equal(x.sent.length, 0);
});

test('review: two unresolved sends and a phone input gain their correlated finals on passive refresh', async t => {
  const empty = { type: 'thread_ledger.timeline.ok', entries: [], next_key: null };
  let latest = empty, answered = false, statusReads = 0;
  const x = reviewHarness({ namespace: 'b'.repeat(63) + '1', timeline: () => latest,
    append: () => new Promise(() => {}) });
  const timers = refreshTimers(x.dom.window);
  x.cc.threadStatus = async (_scope, id, original, request) => { statusReads++; return {
    type: 'thread_ledger.thread.append.status.ok', thread_id: id, original_request_id: original, request_id: request,
    state: answered ? 'answered' : 'delivered', dispatch_id: `dispatch-${original}` }; };
  x.options.transcriptView = { renderTranscriptTimelineHtml({ transcriptItems }) { return transcriptItems.map(item =>
    `<div data-transcript-key='${JSON.stringify(['', item.id])}'>${item.text}</div>`).join(''); } };
  const { panel, input, send } = await openReview(x); t.after(async () => { await panel.destroy(); x.dom.window.close(); });
  for (const text of ['first input', 'second input']) {
    input.value = text; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true })); send.click();
    await flush(); await flush(); await flush();
  }
  assert.equal(x.sent.length, 2); assert.notEqual(x.sent[0].request_id, x.sent[1].request_id);
  const makeInput = payload => ({ ...wire.timeline.entries[1], subject_id: payload.request_id, request_id: payload.request_id,
    text: payload.input, opening_words: payload.input });
  const makeReply = (payload, label) => ({ ...wire.timeline.entries[0], subject_id: label, request_id: payload.request_id,
    text: label, opening_words: label });
  const phone = { ...wire.timeline.entries[1], subject_id: 'phone', request_id: 'phone', text: 'Phone input', opening_words: 'Phone input' };
  const entries = [phone, makeReply(x.sent[1], 'answer 2'), makeInput(x.sent[1]), makeReply(x.sent[0], 'answer 1'), makeInput(x.sent[0])];
  const last = entries.at(-1); latest = { type: 'thread_ledger.timeline.ok', entries,
    next_key: [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] };
  answered = true; timers.runNext();
  for (let i = 0; i < 8; i++) await flush();
  const rows = [...x.dom.window.document.querySelectorAll('[data-transcript-key]')];
  assert.ok(rows.some(row => row.textContent === 'Phone input'));
  assert.equal(rows.find(row => row.textContent === 'answer 1').dataset.threadRequestId, x.sent[0].request_id);
  assert.equal(rows.find(row => row.textContent === 'answer 2').dataset.threadRequestId, x.sent[1].request_id);
  assert.ok(statusReads >= 2); assert.equal(x.sent.length, 2);
});

test('review: delivered per-turn status is not labelled pending', async t => {
  const x = reviewHarness({ namespace: '7'.repeat(64) });
  x.cc.threadStatus = async (_scope, id, original, request) => ({ type: 'thread_ledger.thread.append.status.ok',
    thread_id: id, original_request_id: original, request_id: request, state: 'delivered', dispatch_id: 'dispatch' });
  const { panel, input, send } = await openReview(x); t.after(async () => { await panel.destroy(); x.dom.window.close(); });
  input.value = 'hello'; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true })); send.click();
  await flush(); await flush(); await flush(); await flush();
  assert.match(x.dom.window.document.querySelector('[aria-label="Pending thread inputs"]').textContent, /Delivered/);
});

test('review: answered status retires the recovery row and clears stale live pending announcement', async t => {
  let answer = false; const x = reviewHarness({ namespace: '8'.repeat(64) });
  x.cc.threadStatus = async (_scope, id, original, request) => ({ type: 'thread_ledger.thread.append.status.ok',
    thread_id: id, original_request_id: original, request_id: request, state: answer ? 'answered' : 'delivered', dispatch_id: 'dispatch' });
  const { panel, input, send } = await openReview(x); t.after(async () => { await panel.destroy(); x.dom.window.close(); });
  input.value = 'hello'; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true })); send.click();
  await flush(); await flush(); await flush(); await flush(); answer = true;
  [...x.dom.window.document.querySelectorAll('button')].find(item => item.textContent === 'Check status').click();
  await flush(); await flush();
  assert.equal(x.dom.window.document.querySelectorAll('[data-thread-request-id]').length, 0);
  assert.doesNotMatch(x.dom.window.document.querySelector('[aria-live="polite"]').textContent, /Pending|unresolved/);
});

test('review: Enter routes through the explicit thread send', async t => {
  const x = reviewHarness({ namespace: 'a'.repeat(63) + '1' });
  const { panel, input } = await openReview(x); t.after(async () => { await panel.destroy(); x.dom.window.close(); });
  input.value = 'keyboard'; input.dispatchEvent(new x.dom.window.Event('input', { bubbles: true }));
  input.dispatchEvent(new x.dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
  await flush(); await flush(); await flush(); assert.equal(x.sent.length, 1);
  assert.equal(x.sent[0].input, 'keyboard');
});

test('review: standalone list helper requests both required overview fields', async () => {
  const client = new singleton.constructor(), frames = [];
  client.sendCommand = async payload => { frames.push(payload); return {}; };
  await client.threadList(); assert.deepEqual(frames[0], { type: 'thread_ledger.thread.list', include_context: true, overview: true });
});
