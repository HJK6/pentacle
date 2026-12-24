'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { readTimelinePage } = require('../renderer/next/threads_read_model');
const { mountChat } = require('../renderer/next/chat');
const { createThreadSummarySession } = require('../renderer/next/thread_summary_session');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

const at = minute => `2026-12-23T12:${String(minute).padStart(2, '0')}:00Z`;
const message = (number, extra = {}) => ({ ...wire.timeline.entries[1], subject_kind: 'operator_message',
  subject_stream: 'thread:alpha', subject_id: `message-${number}`, happened_at: at(number), full_text: true,
  text: `The whole of message ${number}, in his words.`, opening_words: `The whole of message ${number}`,
  source_missing: false, ...extra });
const history = (...rows) => {
  const entries = [...rows].reverse();
  const last = entries.at(-1);
  return readTimelinePage({ ...wire.timeline, entries,
    next_key: [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] }).entries.toReversed();
};
const item = (kind, extra = {}) => ({ kind, id: `${kind}-1`, name: `The ${kind}`, created: false, points: [1], ...extra });
const card = (order, minute, items) => ({ saved_at: at(minute), order, items: items || [item('lane')] });
const summary = filings => ({ current: { objective: null, checks: [], decisions: [], progress: null }, events: [], decisions: [], filings });

function mounted(t) {
  const dom = new JSDOM('<section><div id="chat"></div></section>');
  const env = dom.window;
  installSharedChatView(env);
  const host = env.document.querySelector('#chat');
  const chat = mountChat(host);
  t.after(() => { chat.destroy(); env.close(); });
  // The transcript as read, naming each message by its number and each card by its names.
  const shown = () => [...host.querySelectorAll('[data-transcript-key], .thread-filing-card, .thread-event-line')]
    .filter(node => !node.parentElement.closest('[data-transcript-key]'))
    .map(node => node.classList.contains('thread-filing-card') ? [...node.querySelectorAll('b')].map(b => b.textContent).join('+')
      : node.classList.contains('thread-event-line') ? 'line' : node.textContent.match(/message (\d+)/)?.[1]);
  return { env, host, chat, shown };
}

test('a card of one status call draws its lines under one mark, each with its label and name', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1), message(2)), hasOlder: false,
    summary: summary([card(1, 5, [item('spec', { created: true }), item('goal'), item('lane', { created: true })])]) });
  assert.equal(view.host.querySelectorAll('.thread-filing-card').length, 1);
  assert.equal(view.host.querySelectorAll('.thread-filing-mark').length, 1);
  assert.deepEqual([...view.host.querySelectorAll('.thread-filing-row')].map(row => [row.querySelector('small').textContent, row.querySelector('b').textContent]),
    [['Spec created', 'The spec'], ['Goal updated', 'The goal'], ['Lane created', 'The lane']]);
  assert.doesNotMatch(view.host.querySelector('.thread-filing-card').textContent, /P1|1$/);
  assert.deepEqual(view.shown(), ['1', '2', 'The spec+The goal+The lane']);
});

test('cards sit by saved time: at an equal time after the message, two by time and then order', t => {
  const view = mounted(t);
  const named = name => [item('lane', { name })];
  view.chat.ledger({ history: history(message(1), message(3), message(5)), hasOlder: false,
    summary: summary([card(4, 3, named('D')), card(2, 3, named('C')), card(1, 2, named('B')), card(9, 40, named('foot'))]) });
  assert.deepEqual(view.shown(), ['1', 'B', '3', 'C', 'D', '5', 'foot']);
});

test('a card older than the loaded messages waits for that history, then stands at the top', t => {
  const view = mounted(t);
  const cards = [card(1, 2)];
  view.chat.ledger({ history: history(message(5), message(6)), hasOlder: true, summary: summary(cards) });
  assert.deepEqual(view.shown(), ['5', '6']);
  view.chat.ledger({ history: history(message(1), message(5), message(6)), hasOlder: true, summary: summary(cards) });
  assert.deepEqual(view.shown(), ['1', 'The lane', '5', '6']);
  view.chat.ledger({ history: history(message(5), message(6)), hasOlder: false, summary: summary(cards) });
  assert.deepEqual(view.shown(), ['The lane', '5', '6']);
});

test('a later status read moves, adds and drops cards, and a reply without the field draws none', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1), message(2)), hasOlder: false, summary: summary(undefined) });
  assert.deepEqual(view.shown(), ['1', '2']);
  view.chat.updateSummary(summary([card(1, 1)]));
  assert.deepEqual(view.shown(), ['1', 'The lane', '2']);
  view.chat.updateSummary(summary([card(2, 2, [item('goal')]), card(1, 1)]));
  assert.deepEqual(view.shown(), ['1', 'The lane', '2', 'The goal']);
  view.chat.updateSummary(summary([]));
  assert.deepEqual(view.shown(), ['1', '2']);
});

test('a card follows the fact lines of its message and stays through a repaint', t => {
  const view = mounted(t);
  const fact = { kind: 'decision', sequence: 7, saved_at: at(40), choice: 'Choice', active: true,
    source: { happened_at: at(1), subject_kind: 'operator_message', subject_stream: 'thread:alpha', subject_id: 'message-1' } };
  const thread = { history: history(message(1), message(2)), hasOlder: false,
    summary: { ...summary([card(1, 1)]), events: [fact] } };
  view.chat.ledger(thread);
  assert.deepEqual(view.shown(), ['1', 'line', 'The lane', '2']);
  view.chat.ledger({ ...thread, history: history(message(1), message(2), message(3)) });
  assert.deepEqual(view.shown(), ['1', 'line', 'The lane', '2', '3']);
});

test('cards of two messages in one collapsed group follow it in saved order, and stay so', t => {
  const view = mounted(t);
  const answers = [1, 2].map(number => message(number, { text: `Operator answered: choice ${number}` }));
  const cards = [card(1, 1, [item('lane', { name: 'A' })]), card(2, 2, [item('lane', { name: 'B' })])];
  view.chat.ledger({ history: history(...answers), hasOlder: false, summary: summary(cards) });
  const group = view.host.querySelector('details.slot-chat-v3-answers');
  const names = () => [...view.host.querySelectorAll('.thread-filing-card b')].map(b => b.textContent);
  assert.equal(group.querySelector('.thread-filing-card'), null);
  assert.equal(group.nextElementSibling?.textContent.includes('A'), true);
  assert.deepEqual(names(), ['A', 'B']);
  view.chat.updateSummary(summary(cards));
  assert.deepEqual(names(), ['A', 'B']);
});

test('a line with a home says where to open it, and one in no lane has no arrow and no tap', t => {
  const view = mounted(t);
  const opened = [];
  view.env.document.addEventListener('thread-filing-open', event => opened.push(event.detail));
  view.chat.ledger({ history: history(message(1)), hasOlder: false, summary: summary([card(1, 5, [
    item('spec', { lane_id: 'lane-9', goal_id: 'g_9', epic_id: 'epic_9' }), item('goal', { lane_id: 'lane-9', goal_id: 'g_9' }),
    item('lane'), item('spec', { id: 'spec-2', name: 'Loose' }), item('goal', { id: 'goal-2', name: 'Adrift' })])]) });
  const rows = [...view.host.querySelectorAll('.thread-filing-row')];
  for (const row of rows) row.click();
  assert.deepEqual(rows.map(row => [row.tagName, !!row.querySelector('.thread-filing-arrow')]),
    [['BUTTON', true], ['BUTTON', true], ['BUTTON', true], ['DIV', false], ['DIV', false]]);
  assert.deepEqual(opened, [{ laneId: 'lane-9', goalId: 'g_9', specId: 'spec-1' }, { laneId: 'lane-9', goalId: 'g_9' }, { laneId: 'lane-1' }]);
});

test('the status session holds the cards of the newest first page and drops them when it fails', async () => {
  const replies = [];
  let number = 0;
  const session = createThreadSummarySession({ nextId: () => `r${++number}`, onChange() {}, isCurrent: () => true,
    request: async payload => replies.shift()(payload) });
  const page = filings => payload => ({ type: 'thread_ledger.thread.status.ok', request_id: payload.request_id, thread_id: payload.thread_id,
    current: { objective: null, checks: [], decisions: [], progress: null }, events: [], next_before: null,
    freshness: { objective_present: false, last_visible_save_at: null, progress_at: null, operator_messages_since_save: 0 }, ...(filings && { filings }) });
  session.clear('alpha');
  replies.push(page([card(1, 1), { saved_at: 'bad' }]));
  await session.load();
  assert.deepEqual(session.snapshot().filings, [{ saved_at: at(1), order: 1, items: [item('lane')] }]);
  replies.push(page(undefined));
  await session.load({ decisions: true });
  assert.deepEqual(session.snapshot().filings, []);
  replies.push(page([card(2, 2)]));
  await session.load();
  replies.push(() => { throw new Error('denied'); });
  await session.load();
  assert.deepEqual(session.snapshot().filings, []);
});
