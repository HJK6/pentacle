'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { readTimelinePage } = require('../renderer/next/threads_read_model');
const { mountChat } = require('../renderer/next/chat');
const { renderThreadStatusContent } = require('../renderer/next/thread_status_content');
const { mountThreadStatus } = require('../renderer/next/thread_summary_view');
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
const source = number => ({ happened_at: at(number), subject_kind: 'operator_message', subject_stream: 'thread:alpha',
  subject_id: `message-${number}` });
const fact = (kind, sequence, number, extra = {}) => ({ kind, sequence, saved_at: at(40), source: source(number), ...extra });
const decision = (sequence, number, extra) => fact('decision', sequence, number, { choice: `Choice ${sequence}`, active: true, ...extra });
const objective = (sequence, number) => fact('objective', sequence, number, { text: `Aim ${sequence}` });
const check = (sequence, number) => fact('check', sequence, number, { check_id: `check-${sequence}`, text: `Check ${sequence}`, state: 'met' });
const held = ({ objective: aim = null, checks = [], recent = [], events = [], decisions = [] } = {}) =>
  ({ current: { objective: aim, checks, decisions: recent, progress: null }, events, decisions });

function mounted(t) {
  const dom = new JSDOM('<section><div id="chat"></div></section>');
  const env = dom.window;
  installSharedChatView(env);
  const host = env.document.querySelector('#chat');
  const chat = mountChat(host);
  t.after(() => { chat.destroy(); env.close(); });
  const lines = () => [...host.querySelectorAll('.thread-event-line')];
  const read = line => ({ label: line.querySelector('small').textContent, title: line.querySelector('b').textContent,
    number: line.querySelector('.thread-event-number').textContent });
  const after = line => {
    let node = line.previousElementSibling;
    while (node.classList.contains('thread-event-line')) node = node.previousElementSibling;
    return node;
  };
  return { env, host, chat, lines, read, after };
}

test('a saved decision and objective each make one line after their source message, with no marker', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1), message(2)),
    summary: held({ aim: null, objective: objective(3, 1), recent: [decision(7, 2)], events: [decision(7, 2), objective(3, 1)] }) });
  assert.deepEqual(view.lines().map(view.read), [
    { label: 'Objective set', title: 'Aim 3', number: '' },
    { label: 'Decision', title: 'Choice 7', number: 'P7' },
  ]);
  assert.deepEqual(view.lines().map(line => view.after(line).textContent.match(/message \d/)[0]), ['message 1', 'message 2']);
  assert.equal(view.host.querySelector('.thread-source-marker'), null);
});

test('a saved scope is one line with its ring and no number, and a replaced scope keeps its line', t => {
  const view = mounted(t);
  const scope = (sequence, number) => fact('scope', sequence, number, { text: `Scope ${sequence}` });
  const facts = [scope(6, 2), scope(3, 1)];
  view.chat.ledger({ history: history(message(1), message(2)),
    summary: { current: { objective: null, scope: facts[0], checks: [], decisions: [], progress: null }, events: facts, decisions: [] } });
  assert.deepEqual(view.lines().map(view.read), [
    { label: 'Scope set', title: 'Scope 3', number: '' }, { label: 'Scope set', title: 'Scope 6', number: '' },
  ]);
  assert.deepEqual(view.lines().map(line => view.after(line).textContent.match(/message \d/)[0]), ['message 1', 'message 2']);
  const [line] = view.lines();
  const ring = line.querySelector('.thread-event-mark svg circle');
  assert.deepEqual([ring.getAttribute('r'), ring.parentElement.getAttribute('stroke-width'), ring.parentElement.getAttribute('viewBox')], ['3.5', '1.8', '0 0 24 24']);
  assert.equal(line.open, false);
  line.querySelector('summary').click();
  assert.equal(line.open, true);
  assert.equal(line.querySelector('.thread-event-words').textContent, 'The whole of message 1, in his words.');
  line.querySelector('summary').click();
  assert.equal(line.open, false);

  const root = view.env.document.createElement('div');
  renderThreadStatusContent(root, { summary: { ...held({ events: facts }), eventsLoaded: true } });
  const rows = [...root.querySelectorAll('.thread-status-event')];
  assert.deepEqual(rows.map(row => [row.querySelector('small').textContent, row.querySelector('b').textContent,
    row.querySelector('.thread-status-dot.is-scope circle')?.getAttribute('r'), row.classList.contains('key-event')]).sort(),
  [['Scope set', 'Scope 3', '3.5', false], ['Scope set', 'Scope 6', '3.5', false]]);
});

test('a scope held only as the current value still draws its line', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1)),
    summary: { current: { objective: null, scope: fact('scope', 3, 1, { text: 'Web only' }), checks: [], decisions: [], progress: null }, events: [], decisions: [] } });
  assert.deepEqual(view.lines().map(view.read), [{ label: 'Scope set', title: 'Web only', number: '' }]);
});

test('a superseded decision is labelled Superseded and two facts from one message run in sequence order', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1)),
    summary: held({ events: [decision(9, 1), decision(4, 1, { active: false })] }) });
  assert.deepEqual(view.lines().map(line => [view.read(line).label, view.read(line).number, line.classList.contains('superseded')]),
    [['Superseded', 'P4', true], ['Decision', 'P9', false]]);
  assert.equal(view.after(view.lines()[1]), view.after(view.lines()[0]));
});

test('a tap shows the full words of the source message and a second tap hides them', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1)), summary: held({ events: [decision(2, 1)] }) });
  const [line] = view.lines();
  assert.equal(line.open, false);
  line.querySelector('summary').click();
  assert.equal(line.open, true);
  assert.equal(line.querySelector('.thread-event-words').textContent, 'The whole of message 1, in his words.');
  line.querySelector('summary').click();
  assert.equal(line.open, false);
});

test('checks keep their marker, in the order held, and make no line', t => {
  const view = mounted(t);
  const open = { ...check(3, 1), state: 'open', reason: 'Not yet proven' };
  view.chat.ledger({ history: history(message(1)),
    summary: held({ checks: [check(5, 1), open], events: [decision(4, 1), check(5, 1), open] }) });
  assert.equal(view.lines().length, 1);
  const markers = [...view.host.querySelectorAll('.thread-source-marker')];
  assert.equal(markers.length, 1);
  assert.equal(markers[0].querySelector('summary').textContent, 'Check met · Check recorded');
  assert.deepEqual([...markers[0].querySelectorAll('div')].map(node => node.textContent), ['Check 5', 'Check 3', 'Not yet proven']);
});

test('a fact whose source message is not loaded makes no line', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(2)), summary: held({ events: [decision(5, 1)] }) });
  assert.equal(view.lines().length, 0);
});

test('only held facts make lines, and loading earlier messages asks for no status', t => {
  const view = mounted(t);
  const requests = [];
  view.env.cc = { threadSummary: (...args) => requests.push(args), threadStatus: (...args) => requests.push(args) };
  let olderAsked = 0;
  view.chat.markup({ source: {}, actions: { older: () => olderAsked++ } });
  // Thirty facts: the first page holds 6 to 30. Decision 3 is one of the two newest active ones, so `current`
  // carries it. A decision that old and not among those two is in nothing the client holds.
  const page = Array.from({ length: 25 }, (_, index) => fact('progress', 30 - index, 9, { result: 'Step' }));
  page[2] = decision(28, 2);
  const first = held({ recent: [decision(28, 2), decision(3, 1)], events: page });
  view.chat.ledger({ history: history(message(1), message(2)), summary: first, hasOlder: true });
  assert.deepEqual(view.lines().map(line => view.read(line).number), ['P3', 'P28']);
  view.host.querySelector('.threads-older').click();
  assert.equal(olderAsked, 1);
  view.chat.ledger({ history: history(message(0), message(1), message(2)), summary: first });
  assert.deepEqual(view.lines().map(line => view.read(line).number), ['P3', 'P28']);
  assert.deepEqual(requests, []);
  view.chat.updateSummary(held({ recent: [decision(31, 2)], events: [decision(31, 2)] }));
  assert.deepEqual(view.lines().map(line => view.read(line).number), ['P31']);
});

test('on a preview row the line is drawn and does not open', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1, { full_text: false, text: undefined })),
    summary: held({ events: [decision(2, 1)] }) });
  const [line] = view.lines();
  assert.equal(view.read(line).title, 'Choice 2');
  assert.equal(line.querySelector('summary'), null);
  assert.equal(line.querySelector('.thread-event-words'), null);
});

test('an open line stays open when a new message repaints the chat, and no earlier row moves', t => {
  const view = mounted(t);
  const summary = held({ events: [decision(2, 1)] });
  view.chat.ledger({ history: history(message(1), message(2)), summary });
  view.lines()[0].querySelector('summary').click();
  const moved = [];
  new view.env.MutationObserver(records => {
    for (const record of records) for (const node of record.removedNodes) if (node.dataset?.transcriptKey) moved.push(node);
  }).observe(view.host, { childList: true });
  view.chat.ledger({ history: history(message(1), message(2), message(3)), summary });
  return new Promise(resolve => view.env.setTimeout(() => {
    assert.equal(view.lines().length, 1);
    assert.equal(view.lines()[0].open, true);
    assert.equal(view.after(view.lines()[0]).textContent.includes('message 1'), true);
    assert.equal(moved.length, 0);
    resolve();
  }, 0));
});

test('the line and the event log row of one fact carry the same label and title', t => {
  const view = mounted(t);
  const facts = [decision(9, 1), decision(4, 1, { active: false }), objective(2, 1)];
  view.chat.ledger({ history: history(message(1)), summary: held({ events: facts }) });
  const root = view.env.document.createElement('div');
  renderThreadStatusContent(root, { summary: { ...held({ events: facts }), eventsLoaded: true } });
  const log = [...root.querySelectorAll('.thread-status-event')].map(row =>
    [row.querySelector('small').textContent, row.querySelector('b').textContent]).sort();
  assert.deepEqual(view.lines().map(line => [view.read(line).label, view.read(line).title]).sort(), log);
  assert.deepEqual(log.map(([label]) => label), ['Decision', 'Objective set', 'Superseded']);
});

test('lines from a late status read keep a reader at the latest message, or on the message being read', t => {
  const view = mounted(t);
  const scroller = view.host.parentElement;
  const lineHeight = 40;
  let top = 0;
  const height = () => 1000 + view.lines().length * lineHeight;
  Object.defineProperties(scroller, {
    clientHeight: { get: () => 200 }, scrollHeight: { get: height },
    scrollTop: { get: () => top, set: value => { top = Math.max(0, Math.min(value, height() - 200)); } },
  });
  const summary = held({ events: [decision(2, 1)] });
  view.chat.ledger({ history: history(message(1), message(2)) });
  top = 800;
  view.chat.updateSummary(summary);
  assert.equal(top, 840);
  view.chat.updateSummary(held());
  view.env.HTMLElement.prototype.getBoundingClientRect = function () {
    const second = this.textContent.includes('message 2') && this.hasAttribute('data-transcript-key');
    const rowTop = second ? 100 + view.lines().length * lineHeight - top : -top;
    return { top: this === scroller ? 0 : rowTop, bottom: this === scroller ? 200 : rowTop + 50 };
  };
  top = 100;
  view.chat.updateSummary(summary);
  assert.equal(top, 140);
});

test('an open state does not carry to another message that has the same fact number', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1), message(2)), summary: held({ events: [decision(2, 1)] }) });
  view.lines()[0].querySelector('summary').click();
  view.chat.updateSummary(held({ events: [decision(2, 2)] }));
  assert.equal(view.lines()[0].open, false);
});

test('a source message inside a collapsed group gets its line after the group, where it is seen', t => {
  const view = mounted(t);
  const answers = [1, 2].map(number => message(number, { text: `Operator answered: choice ${number}` }));
  view.chat.ledger({ history: history(...answers), summary: held({ events: [decision(9, 1), decision(4, 2)] }) });
  const group = view.host.querySelector('details.slot-chat-v3-answers');
  assert.equal(group.querySelector('.thread-event-line'), null);
  assert.deepEqual(view.lines().map(line => view.read(line).number), ['P4', 'P9']);
  assert.equal(view.lines()[0].previousElementSibling, group);
  assert.equal(view.lines()[1].querySelector('.thread-event-words').textContent, 'Operator answered: choice 1');
});

test('on a summarized message the line follows the bubble and opens to the sent words', t => {
  const view = mounted(t);
  view.chat.ledger({ history: history(message(1, { summary: { text: 'one short point', revision: 1 } })),
    summary: held({ events: [decision(2, 1)] }) });
  const [line] = view.lines();
  assert.ok(line.previousElementSibling.classList.contains('is-summarized'));
  assert.equal(line.querySelector('.thread-event-words').textContent, 'The whole of message 1, in his words.');
});

test('markup in a title or in the source words is shown as text', t => {
  const view = mounted(t);
  const markup = '<img src=x onerror=alert(1)>';
  view.chat.ledger({ history: history(message(1, { text: markup })),
    summary: held({ events: [decision(2, 1, { choice: markup })] }) });
  const [line] = view.lines();
  assert.equal(line.querySelector('b').textContent, markup);
  assert.equal(line.querySelector('.thread-event-words').textContent, markup);
  assert.equal(line.querySelector('img'), null);
});

test('the objective line and its log row draw one target mark, and the Status button and sheet keep the ring', t => {
  const view = mounted(t);
  const aim = objective(2, 1), facts = [decision(9, 1), aim];
  view.chat.ledger({ history: history(message(1)), summary: held({ events: facts }) });
  const root = view.env.document.createElement('div');
  renderThreadStatusContent(root, { summary: { ...held({ aim, events: facts }), eventsLoaded: true } });
  const rows = [...root.querySelectorAll('.thread-status-event')];
  const rowOf = label => rows.find(row => row.querySelector('small').textContent === label);
  const lineOf = label => view.lines().find(line => view.read(line).label === label);
  const target = lineOf('Objective set').querySelector('.thread-event-mark svg');
  assert.ok(target, 'the line draws a mark');
  assert.deepEqual(['viewBox', 'fill', 'stroke', 'stroke-width', 'stroke-linecap', 'stroke-linejoin'].map(name => target.getAttribute(name)),
    ['0 0 24 24', 'none', 'currentColor', '1.6', 'round', 'round']);
  assert.deepEqual([...target.children].map(circle => ['cx', 'cy', 'r', 'fill', 'stroke'].map(name => circle.getAttribute(name))),
    [['12', '12', '9', null, null], ['12', '12', '5', null, null], ['12', '12', '1.6', 'currentColor', 'none']]);
  assert.equal(rowOf('Objective set').querySelector('.thread-status-dot').innerHTML, target.outerHTML);
  assert.equal(view.host.querySelector('.thread-event-mark [class*=ring]'), null);
  assert.equal(lineOf('Decision').querySelector('.thread-event-mark svg'), null);
  assert.equal(rowOf('Decision').querySelector('.thread-status-dot svg'), null);
  assert.ok(root.querySelector('.thread-status-seal .thread-status-ring .thread-status-ring-track'), 'the sheet keeps its ring');

  const panel = view.env.document.createElement('div');
  const status = mountThreadStatus(panel, { body: view.env.document.createElement('div') });
  t.after(() => status.destroy?.());
  assert.ok(panel.querySelector('.thread-status-chip .thread-status-ring-track'), 'the Status button keeps its ring');
});

test('the thread\'s lane colour reaches the target mark on the line and on the log row, and follows a change', t => {
  const view = mounted(t);
  const aim = objective(2, 1), summary = held({ aim, events: [aim] });
  view.chat.ledger({ history: history(message(1)), summary, hue: 'violet' });
  const root = view.env.document.createElement('div');
  renderThreadStatusContent(root, { hue: 'violet', summary: { ...summary, eventsLoaded: true } });
  const colour = element => [element.getAttribute('data-hue'), element.style.getPropertyValue('--thread-lane-color')];
  const [line] = view.lines();
  assert.equal(colour(line)[0], 'violet');
  assert.ok(colour(line)[1], 'the line carries the lane colour');
  assert.deepEqual(colour(root), colour(line));
  assert.equal(root.querySelector('.thread-status-dot.is-objective svg').getAttribute('stroke'), 'currentColor');
  assert.equal(line.querySelector('.thread-event-mark svg').getAttribute('stroke'), 'currentColor');
  // Both marks draw in currentColor, which the stylesheet takes from the lane colour of their carrier.
  const css = require('node:fs').readFileSync('renderer/next/style.css', 'utf8');
  for (const rule of ['.thread-event-line[data-hue],.thread-status-content[data-hue]{--thread-hue:var(--thread-lane-color,var(--thread-neutral))}',
    '.thread-event-line.is-objective .thread-event-mark{color:var(--thread-hue,var(--dim))}',
    '.thread-status-dot.is-objective{color:var(--thread-hue,var(--dim))}']) assert.ok(css.includes(rule), rule);
  view.chat.updateSummary(summary, 'pink');
  assert.equal(colour(view.lines()[0])[0], 'pink');
  assert.notEqual(colour(view.lines()[0])[1], colour(root)[1]);
});
