'use strict';

// A reader further up a chat keeps their rows while a read after a dropped
// connection brings missed rows in, first the newest and then the ones above it.

const assert = require('node:assert/strict');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const { createChatWindow, paneFor } = require('../renderer/next/chat');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');

const CHAT = 'fixture:chat', ROW = 10, VIEW = 400;

function open(t, count) {
  const dom = new JSDOM('<section><div class="thread"><div class="thread-inner"></div></div></section>', { pretendToBeVisual: true, runScripts: 'outside-only' });
  const env = dom.window, element = env.document.querySelector('.thread-inner'), scroller = element.parentElement;
  installSharedChatView(env);
  t.after(() => env.close());
  // Every row is as high as the next, and the list starts at the top of the scroller.
  const rows = () => [...element.querySelectorAll('[data-transcript-key]')];
  let top = 0;
  const box = (y, height) => ({ top: y, bottom: y + height, height, width: 300, left: 0, right: 300 });
  Object.defineProperties(scroller, { clientHeight: { get: () => VIEW }, scrollHeight: { get: () => rows().length * ROW },
    scrollTop: { get: () => top, set: value => { top = Math.max(0, Math.min(value, rows().length * ROW - VIEW)); } } });
  env.Element.prototype.getBoundingClientRect = function () {
    const index = rows().indexOf(this);
    return this === scroller ? box(0, VIEW) : index < 0 ? box(0, 0) : box(index * ROW - top, ROW);
  };
  let items = [];
  const item = seq => ({ id: `r${seq}`, eventKey: `${CHAT}:${seq}`, daemonSeq: seq, text: `Row ${seq}`, kind: 'USER', tone: 'user', isUser: true,
    displayRule: 'bubble:user', eventCase: '', provider: '', source: '', label: '' });
  const range = (from, to) => Array.from({ length: to - from + 1 }, (_, i) => from + i);
  const add = (from, to) => { items = [...items, ...range(from, to).map(item)].sort((a, b) => a.daemonSeq - b.daemonSeq); };
  add(1, count);
  const chat = createChatWindow({ env, actions: { cc: {} }, extras: { laneTargets: () => [], paintMedia() {} }, source: {
    layingOut: () => false, context: () => ({}),
    historyReads: { status: () => ({ message: '', retry: false }), hasOlder: () => false, loadingOlder: () => false, canFill: () => false },
    store: { getState: () => ({}), selectSessionDetail: (_, { visibleCount }) => {
      const shown = visibleCount === 'all' ? items : items.slice(-visibleCount);
      return { streamId: CHAT, transcriptItems: shown, remainingCount: items.length - shown.length };
    } },
  } });
  chat.attachTranscriptScroll(element);
  chat.paintTranscript(element, CHAT);
  const onTop = () => rows().find(row => row.getBoundingClientRect().top >= 0)?.dataset.transcriptKey;
  return { add, onTop, pane: paneFor(element), paint: () => chat.paintTranscript(element, CHAT),
    scrollTo(value) { scroller.scrollTop = value; scroller.dispatchEvent(new env.Event('scroll')); } };
}

test('the reader keeps their row when missed rows come in above the newest one', t => {
  const s = open(t, 150);
  s.scrollTo(200);
  const reading = s.onTop();
  assert.ok(reading && !s.pane.pinned);
  s.add(235, 250); s.paint();
  assert.equal(s.onTop(), reading, 'the newest page lands below the last row');
  s.add(171, 234); s.paint();
  assert.equal(s.onTop(), reading, 'the next page lands above the newest row');
  s.add(151, 170); s.paint();
  assert.equal(s.onTop(), reading);
});
