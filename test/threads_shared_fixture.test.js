'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { mountSharedThreadsFixture } = require('./fixtures/threads_shared_fixture');
const flush = () => new Promise(resolve => setImmediate(resolve));
const key = row => [row.happened_at, row.subject_id, row.subject_kind, row.subject_stream];
function row(id, at, text) {
  return { subject_kind: 'direct_reply', subject_stream: 'fixture:lead', subject_id: id,
    entry_kind: 'direct_reply', happened_at: at, author: 'fixture', opening_words: text,
    detail: '', source_missing: false, pointer: {}, full_text: true, text };
}
function page(entries) {
  return { type: 'thread_ledger.timeline.ok', entries, next_key: entries.length ? key(entries.at(-1)) : null,
    paused: false, reached: {}, text: '' };
}

test('fixture uses shared rows and draft-only composer while keeping cursor and thread selection distinct', async t => {
  const dom = new JSDOM('<div id="root"></div>');
  t.after(() => dom.window.close());
  const root = dom.window.document.querySelector('#root'), calls = [], renders = [];
  const newest = row('2', '2026-01-02T00:00:00Z', 'Newer'), older = row('1', '2026-01-01T00:00:00Z', 'Older');
  const sharedView = installSharedChatView(dom.window);
  const transcriptView = { ...sharedView, renderTranscriptTimelineHtml(detail, ...args) {
    renders.push(detail.transcriptItems.map(item => item.text));
    return sharedView.renderTranscriptTimelineHtml(detail, ...args);
  } };
  const view = mountSharedThreadsFixture(root, { env: dom.window, transcriptView,
    threads: [{ id: 'a', title: 'Thread A' }, { id: 'b', title: 'Thread B' }],
    async readPage(args) {
      calls.push(args);
      if (args.threadId === 'b') return page([]);
      return page(args.afterKey ? [older] : [newest]);
    },
  });
  t.after(() => view.destroy());
  root.querySelector('[aria-label="Open Thread A"]').click(); await flush();
  assert.deepEqual(calls[0], { threadId: 'a', afterKey: null });
  assert.deepEqual(renders.at(-1), ['Newer']);
  const input = root.querySelector('[data-next-message]');
  input.value = 'unsent'; input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); input.focus();
  root.querySelector('.threads-older').click(); await flush();
  assert.deepEqual(calls[1], { threadId: 'a', afterKey: key(newest) });
  assert.deepEqual(renders.at(-1), ['Older', 'Newer']);
  assert.equal(dom.window.document.activeElement, input);
  assert.equal(input.value, 'unsent');
  assert.equal(root.querySelector('[data-next-send]').disabled, true);
  assert.equal(root.querySelector('[data-next-attach]').hidden, true);
  assert.equal(root.querySelector('[data-next-mic]').hidden, true);
  root.querySelector('form').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }));
  assert.equal(input.value, 'unsent');
  root.querySelector('.threads-back').click();
  root.querySelector('[aria-label="Open Thread B"]').click(); await flush();
  assert.equal(root.querySelector('[data-next-message]').value, '');
  root.querySelector('.threads-back').click();
  root.querySelector('[aria-label="Open Thread A"]').click(); await flush();
  assert.equal(root.querySelector('[data-next-message]').value, 'unsent');
});

test('prepending a page defers repaint for an active transcript selection and keeps scroll place', async t => {
  const dom = new JSDOM('<div id="root"></div>');
  t.after(() => dom.window.close());
  const root = dom.window.document.querySelector('#root');
  const newest = row('2', '2026-01-02T00:00:00Z', 'Newer'), older = row('1', '2026-01-01T00:00:00Z', 'Older');
  const view = mountSharedThreadsFixture(root, { env: dom.window, threads: [{ id: 'a', title: 'Thread A' }],
    transcriptView: installSharedChatView(dom.window),
    async readPage({ afterKey }) { return page(afterKey ? [older] : [newest]); },
  });
  t.after(() => view.destroy());
  root.querySelector('[aria-label="Open Thread A"]').click(); await flush();
  const history = root.querySelector('.threads-history');
  Object.defineProperty(history, 'scrollHeight', { configurable: true, get: () => history.textContent.includes('Older') ? 200 : 100 });
  history.scrollTop = 20;
  const selection = dom.window.getSelection(), range = dom.window.document.createRange();
  const textNode = history.querySelector('.slot-chat-line').firstChild;
  range.setStart(textNode, 0); range.setEnd(textNode, 3); selection.removeAllRanges(); selection.addRange(range);
  root.querySelector('.threads-older').click(); await flush();
  assert.equal(selection.toString(), 'New'); assert.equal(history.textContent.includes('Older'), false);
  selection.removeAllRanges(); dom.window.document.dispatchEvent(new dom.window.Event('selectionchange'));
  assert.equal(history.textContent.includes('Older'), true); assert.equal(history.scrollTop, 120);
});

test('thread events remain system activity while direct replies render as answers', async t => {
  const dom = new JSDOM('<div id="root"></div>');
  t.after(() => dom.window.close());
  const root = dom.window.document.querySelector('#root'), renders = [];
  const event = { ...row('event-1', '2026-01-01T00:00:00Z', 'Thread renamed'),
    subject_kind: 'thread_event', subject_stream: '', entry_kind: 'thread_event' };
  delete event.full_text; delete event.text;
  const reply = row('2', '2026-01-02T00:00:00Z', 'An ordinary answer');
  const sharedView = installSharedChatView(dom.window);
  const view = mountSharedThreadsFixture(root, { env: dom.window, threads: [{ id: 'a', title: 'Thread A' }],
    transcriptView: { ...sharedView, renderTranscriptTimelineHtml(detail, ...args) { renders.push(detail.transcriptItems); return sharedView.renderTranscriptTimelineHtml(detail, ...args); } },
    async readPage() { return page([reply, event]); },
  });
  t.after(() => view.destroy());
  root.querySelector('[aria-label="Open Thread A"]').click(); await flush();
  const items = renders.at(-1);
  const system = items.find(item => item.text === 'Thread renamed');
  const answer = items.find(item => item.text === 'An ordinary answer');
  assert.equal(system.kind, 'SYSTEM'); assert.equal(system.tone, 'system');
  assert.equal(system.displayRule, 'activity:thread-event'); assert.equal(system.isUser, false);
  assert.equal(answer.kind, 'ASSIST_TEXT'); assert.equal(answer.tone, 'assistant');
  assert.equal(answer.displayRule, 'bubble:assistant');
});
