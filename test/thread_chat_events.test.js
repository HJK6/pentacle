'use strict';
// Check rows and rename rows in Web chat.
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { readTimelinePage } = require('../renderer/next/threads_read_model');
const { mountChat, createChatWindow } = require('../renderer/next/chat');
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

// Where a reader is held. Messages are 100 high, fact lines 40, the viewport 200.
function measured(t) {
  const view = mounted(t);
  const scroller = view.host.parentElement;
  let top = 0, resized = () => {}, anchorOnce = null;
  // Only messages and fact lines take room, for heights and for positions alike.
  const drawn = node => node.classList.contains('thread-event-line') ? 40 : node.hasAttribute('data-transcript-key') ? 100 : 0;
  const height = () => [...view.host.children].reduce((sum, node) => sum + drawn(node), 0);
  const clamp = value => Math.max(0, Math.min(value, height() - 200));
  view.env.ResizeObserver = class { constructor(callback) { resized = callback; } observe() {} disconnect() {} };
  Object.defineProperties(scroller, {
    clientHeight: { get: () => { if (anchorOnce?.()) { anchorOnce = null; top -= 40; } return 200; } },
    scrollHeight: { get: height },
    // Removing lines can clamp the viewport before the next scroll event.
    scrollTop: { get: () => (top = clamp(top)), set: value => { top = clamp(value); } },
  });
  view.env.HTMLElement.prototype.getBoundingClientRect = function () {
    if (this === scroller) return { top: 0, bottom: 200, width: 600, height: 200 };
    let y = 0;
    for (let node = this.previousElementSibling; node; node = node.previousElementSibling) y += drawn(node);
    return { top: y - top, bottom: y - top + drawn(this), width: 600, height: drawn(this) };
  };
  const scrolled = () => scroller.dispatchEvent(new view.env.Event('scroll'));
  // The first message in view and where its top is.
  const reading = () => {
    const row = [...view.host.querySelectorAll('[data-transcript-key]')].find(item => item.getBoundingClientRect().bottom > 0);
    return { message: row.textContent.match(/message \d|Row \d/)[0], offset: row.getBoundingClientRect().top };
  };
  return { ...view, scroller, scrolled, reading, resize: () => resized(), top: () => top, end: () => height() - 200,
    read: value => { scroller.scrollTop = value; scrolled(); }, anchorWhen: condition => { anchorOnce = condition; } };
}
const four = [message(1), message(2), message(3), message(4)];
// A thread pane with its real newest-follower.
function following(t) {
  const view = measured(t);
  const windowed = createChatWindow({ source: {}, actions: {}, extras: {}, env: view.env });
  view.chat.setScroll(windowed.attachTranscriptScroll(view.host));
  let summary = held();
  view.chat.ledger({ history: history(...four), summary }, false);
  assert.deepEqual(view.reading(), { message: 'message 1', offset: 0 }, 'the fixture starts at message 1');
  const paint = rows => view.chat.ledger({ history: history(...rows), summary });
  const status = next => { summary = next; view.chat.updateSummary(next); };
  // Everything the page does after a change: the scroll event, the resize and a repaint.
  const settle = () => { view.scrolled(); view.resize(); paint(four); view.scrolled(); view.resize(); };
  return { ...view, paint, status, settle };
}
const above = () => held({ checks: [check(6, 1)] });
const around = () => held({ checks: [check(6, 1), { ...check(7, 4), check_id: 'second' }] });

test('a status that answers late does not move a reader who is a little above the newest message', t => {
  const view = following(t);
  view.read(160); // 40 above the end
  const before = view.reading();
  assert.equal(before.message, 'message 2');
  view.status(held({ checks: [check(6, 4)] }));
  view.settle();
  assert.equal(view.top(), 160);
  assert.deepEqual(view.reading(), before);
  view.paint([...four, message(5)]);
  assert.equal(view.top(), 160, 'the new line left them 80 above the end, where a new message does not take them, as before');
});

test('a failed read does not send a reader to the newest message when the shorter chat puts them near it', t => {
  const view = following(t);
  view.status(around());
  view.read(190); // 90 above the end
  const before = view.reading();
  assert.equal(before.message, 'message 2');
  view.status(held());
  view.settle();
  assert.equal(view.top(), 150);
  assert.deepEqual(view.reading(), before);
});

test('a reader at the newest message stays there when a check moves to it and the height stays', t => {
  const view = following(t);
  view.status(above());
  view.read(240);
  // What the browser's own scroll anchoring does when a line above the view is removed.
  view.anchorWhen(() => view.under(view.lines()[0]) === 'message 4');
  view.status(held({ checks: [check(9, 4)] }));
  assert.equal(view.top(), 240, 'at once, before any resize or repaint');
  view.settle();
  assert.equal(view.top(), 240);
});

for (const [distance, newest] of [[2, true], [3, false], [79, false], [80, false]]) {
  test(`a late status ${distance} px above the end ${newest ? 'keeps the reader at the newest message' : 'keeps the reader in place'}`, t => {
    const view = following(t);
    view.read(200 - distance);
    const before = view.reading();
    assert.equal(before.message, 'message 2');
    view.status(held({ checks: [check(6, 4)] }));
    view.settle();
    assert.equal(view.top(), newest ? 240 : 200 - distance);
    if (!newest) assert.deepEqual(view.reading(), before);
  });
}

for (const distance of [3, 79]) {
  test(`a failed read keeps a reader ${distance} px above the end on the same message`, t => {
    const view = following(t);
    view.status(above());
    view.read(240 - distance);
    const before = view.reading();
    assert.equal(before.message, 'message 2');
    view.status(held());
    view.settle();
    assert.equal(view.top(), 200 - distance);
    assert.deepEqual(view.reading(), before);
    assert.equal(view.lines().length, 0);
  });
  test(`recovery keeps a reader ${distance} px above the end on the same message and draws one line`, t => {
    const view = following(t);
    view.read(200 - distance);
    const before = view.reading();
    assert.equal(before.message, 'message 2');
    view.status(above());
    view.settle();
    assert.equal(view.top(), 240 - distance);
    assert.deepEqual(view.reading(), before);
    assert.equal(view.lines().length, 1);
  });
}

for (const distance of [0, 2]) {
  test(`a failed read ${distance} px above the end stays at the newest message`, t => {
    const view = following(t);
    view.status(around());
    view.read(280 - distance);
    view.status(held());
    view.settle();
    assert.equal(view.top(), 200);
    assert.equal(view.lines().length, 0);
  });
  test(`recovery ${distance} px above the end stays at the newest message and draws each line once`, t => {
    const view = following(t);
    view.read(200 - distance);
    view.status(around());
    view.settle();
    assert.equal(view.top(), 280);
    assert.equal(view.lines().length, 2);
  });
}

for (const [distance, follows] of [[79, true], [80, false]]) {
  test(`after a status change a new message ${follows ? 'takes' : 'leaves'} a reader ${distance} px above the end`, t => {
    const view = following(t);
    view.status(above());
    view.read(240 - distance);
    view.status(held({ checks: [check(6, 1, 'open')] }));
    view.settle();
    assert.equal(view.top(), 240 - distance);
    view.paint([...four, message(5)]);
    assert.equal(view.top(), follows ? 340 : 240 - distance);
  });
}

test('a reader who scrolls after a status change is where they put themselves', t => {
  const view = following(t);
  view.read(160);
  view.status(held({ checks: [check(6, 4)] }));
  view.settle();
  view.read(100);
  view.settle();
  assert.equal(view.top(), 100);
  view.read(view.end());
  view.status(held());
  view.settle();
  assert.equal(view.top(), view.end());
});

function leadChat(t) {
  const view = measured(t), stream = 'thread:alpha';
  let summary = held();
  const item = seq => ({ id: `r${seq}`, eventKey: `${stream}:${seq}`, messageId: `message-${seq}`, daemonSeq: seq, text: `Row ${seq}`, kind: 'USER', tone: 'user',
    isUser: true, displayRule: 'bubble:user', eventCase: '', provider: '', source: '', label: '' });
  const items = [1, 2, 3, 4].map(item);
  const windowed = createChatWindow({ env: view.env, actions: { cc: {} }, extras: { laneTargets: () => [], paintMedia() {} }, source: {
    layingOut: () => false, context: () => ({ thread: { id: 'alpha', summary } }),
    historyReads: { status: () => ({ message: '', retry: false }), hasOlder: () => false, loadingOlder: () => false, canFill: () => false },
    store: { getState: () => ({}), selectSessionDetail: (_, { visibleCount }) => {
      const shown = visibleCount === 'all' ? items : items.slice(-visibleCount);
      return { streamId: stream, transcriptItems: shown, remainingCount: items.length - shown.length };
    } },
  } });
  windowed.attachTranscriptScroll(view.host);
  const paint = () => {
    summary = { ...summary };
    windowed.paintTranscript(view.host, stream);
  };
  // The card renders with the fresh snapshot before the explicit summary update.
  const status = next => {
    summary = next;
    paint();
    windowed.updateNativeSummary(view.host, stream, summary, null);
    view.scrolled();
    view.resize();
    paint();
    view.resize();
  };
  paint();
  return { ...view, status, add() { items.push(item(5)); paint(); } };
}

for (const distance of [40, 120]) {
  test(`lead chat recovers after a moved check and failed read starting ${distance} px from newest`, t => {
    const view = leadChat(t);
    const facts = number => held({ checks: [check(6, number)], events: [decision(7, 4), decision(8, 4)] });
    view.status(facts(1));
    assert.equal(view.lines().length, 3);
    view.read(view.end() - distance);
    const before = view.reading();
    // The browser anchors the message when the check moves below it.
    view.anchorWhen(() => view.lines()[0]?.previousElementSibling.textContent.includes('Row 4'));
    view.status(facts(4));
    assert.deepEqual(view.reading(), before);
    view.status(held());
    assert.equal(view.lines().length, 0);
    assert.equal(view.end() - view.top(), distance === 40 ? 0 : 40);
    view.status(facts(4));
    assert.equal(view.lines().length, 3);
    if (distance === 40) assert.equal(view.top(), view.end(), 'recovery follows the clamped reader');
    else assert.deepEqual(view.reading(), before);
    const top = view.top();
    view.add();
    assert.equal(view.top(), distance === 40 ? view.end() : top);
  });
}

for (const distance of [2, 3, 40, 79, 80]) {
  test(`a lead chat repaint and a new message respect a reader ${distance} px from newest`, t => {
    const view = leadChat(t);
    view.read(view.end() - distance);
    view.status(above());
    assert.equal(view.top(), distance <= 2 ? view.end() : view.end() - distance);
    const top = view.top();
    view.add();
    assert.equal(view.top(), distance < 80 ? view.end() : top);
  });
}

test('an older page after a hold near the end keeps the same reader, and a new message still takes them', t => {
  const view = following(t);
  view.status(above());
  view.read(200); // 40 above the end
  view.status(held({ checks: [check(6, 1, 'open')] }));
  view.settle();
  const before = view.reading();
  assert.equal(before.message, 'message 2');
  const older = [message(0), ...four];
  for (let repaint = 0; repaint < 2; repaint++) {
    view.paint(older);
    view.scrolled();
    view.resize();
    assert.equal(view.top(), 300, 'the same message, under the older one');
    assert.deepEqual(view.reading(), before);
  }
  view.paint([...older, message(5)]);
  assert.equal(view.top(), view.end());
});
