'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { readTimelinePage } = require('../renderer/next/threads_read_model');
const { mountChat } = require('../renderer/next/chat');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

const WORDS = 'The whole long message typed into this thread, in his words.';
const input = { ...wire.timeline.entries[1], subject_kind: 'operator_message', subject_stream: 'thread:alpha',
  subject_id: 'send-thread-1', full_text: true, text: WORDS, source_missing: false };
const page = rows => {
  const last = rows.at(-1);
  return { ...wire.timeline, entries: rows, next_key: [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] };
};
const summary = (revision, text) => ({ text, revision });

test('a thread history row carries its summary on his message only', () => {
  const entries = readTimelinePage(page([{ ...input, summary: summary(1, 'one point') }])).entries;
  assert.deepEqual(entries[0].summary, summary(1, 'one point'));
  for (const patch of [{ source_missing: true }, { full_text: false, text: undefined }, { subject_kind: 'publication' }, { summary: { text: '', revision: 1 } }]) {
    const row = readTimelinePage(page([{ ...input, summary: summary(1, 'one point'), ...patch }])).entries[0];
    assert.equal(row.summary, undefined, JSON.stringify(patch));
  }
});

test('the thread view draws the read summary and updates on a push without a new read', t => {
  const dom = new JSDOM('<section><div id="chat"></div></section>');
  const env = dom.window;
  installSharedChatView(env);
  let state = {};
  const listeners = new Set();
  env.PentacleChatStore = { getState: () => state, subscribe: fn => { listeners.add(fn); return () => listeners.delete(fn); } };
  const push = next => { state = { messageSummaries: next }; for (const fn of listeners) fn(state); };
  const host = env.document.querySelector('#chat');
  const chat = mountChat(host);
  t.after(() => { chat.destroy(); env.close(); });
  const points = () => [...host.querySelectorAll('.slot-chat-summary-points li')].map(node => node.textContent);

  chat.ledger({ history: readTimelinePage(page([input])).entries });
  assert.equal(host.querySelector('[data-summary-flip]'), null);
  push({ 'thread:alpha': { 'send-thread-1': summary(2, 'pushed point') } });
  assert.deepEqual(points(), ['pushed point']);
  chat.ledger({ history: readTimelinePage(page([{ ...input, summary: summary(1, 'older read') }])).entries });
  assert.deepEqual(points(), ['pushed point'], 'the higher revision wins');
  chat.ledger({ history: readTimelinePage(page([{ ...input, summary: summary(3, 'newer read') }])).entries });
  assert.deepEqual(points(), ['newer read']);
  chat.destroy();
  assert.equal(listeners.size, 0);
});

test('a push while the thread pane is hidden keeps the newer read that is waiting to draw', t => {
  const dom = new JSDOM('<section><div id="chat"></div></section>');
  const env = dom.window;
  installSharedChatView(env);
  let state = {};
  const listeners = new Set();
  env.PentacleChatStore = { getState: () => state, subscribe: fn => { listeners.add(fn); return () => listeners.delete(fn); } };
  const host = env.document.querySelector('#chat');
  const chat = mountChat(host);
  t.after(() => { chat.destroy(); env.close(); });
  chat.ledger({ history: readTimelinePage(page([input])).entries });
  host.parentElement.hidden = true;
  const later = { ...input, subject_id: 'send-thread-2', happened_at: '2027-01-01T00:00:00Z', text: 'A later message' };
  chat.ledger({ history: readTimelinePage(page([input, later])).entries });
  state = { messageSummaries: { 'thread:alpha': { 'send-thread-1': summary(1, 'pushed point') } } };
  for (const fn of listeners) fn(state);
  host.parentElement.hidden = false;
  chat.resume();
  assert.match(host.textContent, /A later message/);
  assert.match(host.textContent, /pushed point/);
});

test('a pushed summary is left off a preview or missing source, as a read leaves it off', t => {
  const dom = new JSDOM('<section><div id="chat"></div></section>');
  const env = dom.window;
  installSharedChatView(env);
  env.PentacleChatStore = { subscribe: () => () => {},
    getState: () => ({ messageSummaries: { 'thread:alpha': { 'send-thread-1': summary(2, 'pushed point') } } }) };
  const host = env.document.querySelector('#chat');
  const chat = mountChat(host);
  t.after(() => { chat.destroy(); env.close(); });
  for (const patch of [{ full_text: false, text: undefined }, { source_missing: true }]) {
    chat.ledger({ history: readTimelinePage(page([{ ...input, ...patch }])).entries });
    assert.equal(host.querySelector('[data-summary-flip]'), null, JSON.stringify(patch));
    assert.doesNotMatch(host.textContent, /pushed point/);
  }
  chat.ledger({ history: readTimelinePage(page([input])).entries });
  assert.ok(host.querySelector('[data-summary-flip]'));
});
