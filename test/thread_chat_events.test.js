'use strict';
// Check rows and rename rows in Web chat.
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { readTimelinePage } = require('../renderer/next/threads_read_model');
const { mountChat } = require('../renderer/next/chat');
const { renderThreadStatusContent } = require('../renderer/next/thread_status_content');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

const at = minute => `2026-12-23T12:${String(minute).padStart(2, '0')}:00Z`;
const message = (number, words = `The whole of message ${number}, in his words.`) => ({ ...wire.timeline.entries[1],
  subject_kind: 'operator_message', subject_stream: 'thread:alpha', subject_id: `message-${number}`, happened_at: at(number),
  full_text: true, text: words, opening_words: words, source_missing: false });
const threadEvent = (number, detail, title, extra = {}) => ({ subject_kind: 'thread_event', entry_kind: 'thread_event',
  subject_stream: 'thread:alpha', subject_id: `event-${number}`, author: 'operator', happened_at: at(number),
  written_at: at(number), opening_words: title, pointer: { thread_id: 'alpha' }, detail, source_missing: false, ...extra });
const history = (...rows) => {
  const entries = [...rows].reverse();
  const last = entries.at(-1);
  return readTimelinePage({ ...wire.timeline, entries,
    next_key: [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] }).entries.toReversed();
};
const source = number => ({ happened_at: at(number), subject_kind: 'operator_message', subject_stream: 'thread:alpha',
  subject_id: `message-${number}` });
const check = (sequence, number, state = 'met', text = 'The designs are in the Design library') =>
  ({ kind: 'check', sequence, saved_at: at(40), source: source(number), check_id: 'web-mocks', text, state });
const decision = (sequence, number) => ({ kind: 'decision', sequence, saved_at: at(40), source: source(number),
  choice: `Choice ${sequence}`, active: true });
const held = ({ checks = [], events = [] } = {}) =>
  ({ current: { objective: null, checks, decisions: [], progress: null }, events, decisions: [] });

function mounted(t) {
  const dom = new JSDOM('<section><div id="chat"></div></section>');
  const env = dom.window;
  installSharedChatView(env);
  const host = env.document.querySelector('#chat');
  const chat = mountChat(host);
  t.after(() => { chat.destroy(); env.close(); });
  const lines = () => [...host.querySelectorAll('.thread-event-line')];
  const read = line => ({ label: line.querySelector('small').textContent, mark: line.querySelector('.thread-event-mark').textContent,
    title: line.querySelector('b').textContent, number: line.querySelector('.thread-event-number').textContent });
  const under = line => {
    let node = line.previousElementSibling;
    while (node.classList.contains('thread-event-line')) node = node.previousElementSibling;
    return node.textContent.match(/message \d/)[0];
  };
  const rows = () => [...host.querySelectorAll('[data-transcript-key]')].map(row => row.textContent);
  return { env, host, chat, lines, read, under, rows };
}

test('a check reads after its source as Met or Open with its mark and full words, and opens to the source', t => {
  const view = mounted(t);
  const long = `${'Every design is in the library. '.repeat(12)}End`;
  view.chat.ledger({ history: history(message(1)),
    summary: held({ checks: [check(6, 1, 'open', long)], events: [decision(4, 1)] }) });
  assert.deepEqual(view.lines().map(view.read), [
    { label: 'Decision', mark: '', title: 'Choice 4', number: 'P4' },
    { label: 'Open', mark: '○', title: long, number: '' },
  ]);
  const line = view.lines()[1];
  line.querySelector('summary').click();
  assert.equal(line.querySelector('.thread-event-words').textContent, 'The whole of message 1, in his words.');
  view.chat.updateSummary(held({ checks: [check(9, 1)], events: [decision(4, 1)] }));
  assert.deepEqual(view.lines().map(view.read).at(-1),
    { label: 'Met', mark: '✓', title: 'The designs are in the Design library', number: '' });
  assert.ok(view.lines().at(-1).classList.contains('met'));
  assert.doesNotMatch(view.host.textContent, /Check met|Check recorded|Criterion/);
});

test('only the current revision of a check is drawn, and it waits for its own message', t => {
  const view = mounted(t);
  const summary = held({ checks: [check(9, 2)], events: [check(9, 2), check(6, 1, 'open')] });
  view.chat.ledger({ history: history(message(1)), summary, hasOlder: true });
  assert.equal(view.lines().length, 0);
  view.chat.ledger({ history: history(message(0), message(1), message(2)), summary });
  assert.deepEqual(view.lines().map(line => [view.read(line).label, view.under(line)]), [['Met', 'message 2']]);
  view.chat.updateSummary(held({ checks: [check(11, 3)], events: [check(11, 3), check(9, 2)] }));
  assert.equal(view.lines().length, 0);
  view.chat.ledger({ history: history(message(1), message(2), message(3)),
    summary: held({ checks: [check(11, 3)] }) });
  assert.deepEqual(view.lines().map(view.under), ['message 3']);
});

test('a check without its words makes no line and leaves the message', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1)), summary: held({ checks: [check(6, 1, 'met', '')] }) });
  assert.equal(view.lines().length, 0);
  assert.match(view.host.textContent, /message 1/);
});

test('a rename says what the thread was renamed to, at its own place, and never reads as speech', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1, 'Threads design'), threadEvent(2, 'renamed', 'Threads design'),
    threadEvent(3, 'renamed', 'Activity'), message(4)), summary: held() });
  const rows = view.rows();
  assert.equal(rows.length, 4);
  assert.match(rows[0], /Threads design/);
  assert.doesNotMatch(rows[0], /Renamed/);
  assert.match(rows[1], /Renamed to Threads design/);
  assert.match(rows[2], /Renamed to Activity/);
});

test('a rename without a usable title or without its source reads Thread renamed and shows no saved title', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(threadEvent(1, 'renamed', ''), threadEvent(2, 'renamed', 'Kept private',
    { source_missing: true })), summary: held() });
  const rows = view.rows();
  assert.equal(rows.length, 2);
  for (const row of rows) assert.match(row, /Thread renamed/);
  assert.doesNotMatch(view.host.innerHTML, /Kept private/);
});

test('each Status log row shows its label and its words once', t => {
  const view = mounted(t);
  const root = view.env.document.createElement('div');
  renderThreadStatusContent(root, { summary: { ...held({ events: [check(6, 1, 'open'), decision(4, 1)] }), eventsLoaded: true } });
  const rows = [...root.querySelectorAll('.thread-status-event')];
  assert.deepEqual(rows.map(row => [row.querySelectorAll('small').length, row.querySelectorAll('b').length]), [[1, 1], [1, 1]]);
  assert.deepEqual(rows.map(row => row.querySelector('small').textContent).sort(), ['Criterion open', 'Decision']);
});

test('a check that moves or is withdrawn keeps the message being read in place, also when the height stays', t => {
  const view = mounted(t);
  const scroller = view.host.parentElement;
  let top = 0;
  const height = () => 1000 + view.lines().length * 40;
  Object.defineProperties(scroller, {
    clientHeight: { get: () => 200 }, scrollHeight: { get: height },
    scrollTop: { get: () => top, set: value => { top = Math.max(0, Math.min(value, height() - 200)); } },
  });
  view.env.HTMLElement.prototype.getBoundingClientRect = function () {
    if (this === scroller) return { top: 0, bottom: 200 };
    let y = 0;
    for (let node = this.previousElementSibling; node; node = node.previousElementSibling)
      y += node.classList.contains('thread-event-line') ? 40 : 100;
    return { top: y - top, bottom: y - top + 100 };
  };
  view.chat.ledger({ history: history(message(1), message(2), message(3)) });
  view.chat.updateSummary(held({ checks: [check(6, 1)] }));
  top = 250; // message 2 is the first one in view
  view.chat.updateSummary(held({ checks: [check(9, 3)] }));
  assert.equal(top, 210, 'the check moved below the message being read');
  view.chat.updateSummary(held({ checks: [check(11, 1)] }));
  assert.equal(top, 250, 'and back above it');
  view.chat.updateSummary(held());
  assert.equal(top, 210, 'a failed read withdraws the line');
  view.chat.updateSummary(held({ checks: [check(11, 1)] }));
  assert.equal(top, 250, 'the next good read restores it');
  assert.equal(view.lines().length, 1);
});
