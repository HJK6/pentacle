'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { mountChat, chatFor } = require('../renderer/next/chat');
const next = path.join(__dirname, '../renderer/next');

function assertHistoryOwnership(source) {
  assert.doesNotMatch(source, /\b(?:renderTranscriptTimelineHtml|replaceTranscriptHtml|withThreadSends|threadChatEntries)\b/, 'History projection and rendering belong to Chat');
  assert.doesNotMatch(source, /\b(?:inner|transcript|historyContent)\s*\.(?:innerHTML|textContent|replaceChildren)\b/, 'Conversation DOM belongs to Chat');
  assert.doesNotMatch(source, /\bthread_history\b/, 'Retired history renderer cannot be loaded');
}

test('history adapters only supply authorized data and actions to Chat', () => {
  for (const file of ['entry.js', 'chat_card.js', 'threads.js', 'thread_panel.js', 'thread_summary_view.js']) {
    assertHistoryOwnership(fs.readFileSync(path.join(next, file), 'utf8'));
  }
  assert.equal(fs.existsSync(path.join(next, 'thread_history.js')), false);
  assert.throws(() => assertHistoryOwnership('const rows = history.map(x => x.text); inner.innerHTML = rows.join(\'\');'));
  assert.throws(() => assertHistoryOwnership('const { withThreadSends: join } = require(\'./chat\'); join(history, sends);'));
  assert.throws(() => assertHistoryOwnership('const { renderTranscriptTimelineHtml: paint } = view; paint(detail);'));
});

test('one Chat owns each pane, including an aliased mount and its pending send projection', t => {
  const dom = new JSDOM('<section><div id="chat"></div></section>');
  installSharedChatView(dom.window);
  const host = dom.window.document.querySelector('#chat');
  const chat = mountChat(host), alias = mountChat;
  t.after(() => { chat.destroy(); dom.window.close(); });
  assert.equal(chatFor(host), chat);
  assert.throws(() => alias(host), /already mounted/);
  const history = [
    { identity: ['reply','stream','1'], kind: 'reply', text: 'An answer', happenedAt: '2026-12-23T00:03:00Z' },
    { identity: ['event','stream','2'], kind: 'event', text: 'Activity' },
    { identity: ['event','stream','3'], kind: 'event', text: '…' },
    { identity: ['event','stream','4'], kind: 'event', text: 'Thread parked' },
  ];
  const sends = new Map([['req', { local: true, text: 'Pending input', sendState: 'sending', happenedAt: '2026-12-23T00:01:00Z' }]]);
  const projection = { history, writable: true, sends };
  const assertRows = () => {
    const rows = [...host.querySelectorAll('[data-transcript-key]')];
    assert.equal(rows.length, 3);
    assert.match(rows[0].textContent, /Pending input/);
    assert.match(rows[1].textContent, /An answer/);
    assert.match(rows[2].textContent, /Thread parked/);
    assert.doesNotMatch(host.textContent, /Activity/);
  };
  chat.ledger(projection); assertRows();
  const first = host.querySelector('[data-transcript-key]');
  chat.ledger(projection); assertRows();
  assert.equal(host.querySelector('[data-transcript-key]'), first);
  chat.ledger({ ...projection, sends: new Map() });
  assert.throws(assertRows, { name: 'AssertionError' });
  assert.equal(history.length, 4, 'Event log source stays intact');
  chat.ledger({ ...projection, writable: false });
  assert.doesNotMatch(host.textContent, /Activity/, 'read-only conversation hides wordless activity');
});
