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

// Chat is the only way to a message box. Nothing else may load the delivery
// module, take the editor out of its module or build a box of its own.
function assertComposerOwnership(file, source) {
  if (file !== 'chat.js') assert.doesNotMatch(source, /require\(\s*['"`][^'"`]*\/chat_delivery(?:\.js)?['"`]\s*\)/, 'Only Chat loads the delivery module');
  if (file === 'composer.js') return;
  assert.doesNotMatch(source, /require\(\s*['"`][^'"`]*\/thread_composer(?:\.js)?['"`]\s*\)/, 'The separate thread composer is retired');
  for (const [statement, names] of source.matchAll(/([^\n;]*)require\(\s*['"`][^'"`]*\/composer(?:\.js)?['"`]\s*\)[^\n;]*/g)) {
    assert.match(statement, /^\s*const\s*\{[^}]*\}\s*=\s*require\([^)]*\)\s*$/, 'Name what is taken from the editor module');
    if (file !== 'chat.js') assert.doesNotMatch(names, /mountComposer/, 'Only Chat mounts the editor');
  }
  if (!['entry.js', 'chat_card.js', 'threads.js', 'thread_panel.js', 'thread_opening.js', 'chat.js', 'chat_delivery.js'].includes(file)) return;
  assert.doesNotMatch(source, /\btextarea\b/, 'Message boxes come from the common editor');
}

test('only Chat mounts a composer and an aliased mount fails the check', () => {
  const files = fs.readdirSync(next).filter(file => file.endsWith('.js'));
  assert.ok(files.includes('chat_delivery.js')); assert.equal(files.includes('thread_composer.js'), false);
  for (const file of files) assertComposerOwnership(file, fs.readFileSync(path.join(next, file), 'utf8'));
  const panel = fs.readFileSync(path.join(next, 'thread_panel.js'), 'utf8');
  assertComposerOwnership('thread_panel.js', panel);
  const load = 'require'; // The packaging check reads a literal import as a real one.
  for (const bypass of [
    `const { mountComposer: box } = ${load}('./composer'); box({ host });`,
    `const editor = ${load}('./composer'); editor['mount' + 'Composer']({ host });`,
    `${load}('./composer').mountComposer({ host });`,
    `const { mountLedgerComposer: box } = ${load}('./chat_delivery'); box(host, {});`,
    `const delivery = ${load}('./chat_delivery.js'); delivery.mountLedgerComposer(host, { compose });`,
    "const box = document.createElement('textarea'); host.append(box);",
  ]) assert.throws(() => assertComposerOwnership('thread_panel.js', panel + '\n' + bypass), { name: 'AssertionError' }, bypass);
  assert.deepEqual(Object.keys(require('../renderer/next/chat')).filter(name => /editor|composer/i.test(name)), [],
    'Chat hands out no unowned mount');
});

test('each Chat pane has one composer, also when a second mount is aliased or late', async t => {
  const dom = new JSDOM('<section><div id="chat"></div><div id="editor"></div><div id="other"></div></section>');
  const $ = css => dom.window.document.querySelector(css);
  const chat = mountChat($('#chat')); t.after(() => { chat.destroy(); dom.window.close(); });
  const boxes = () => dom.window.document.querySelectorAll('[data-next-message]').length;
  const options = { host: $('#editor'), streamId: 'fixture:chat', draftOnly: true, env: dom.window };
  const first = chat.compose(options), alias = chat.compose;
  assert.throws(() => alias({ ...options, host: $('#other') }), /composer unavailable/);
  assert.equal(boxes(), 1, 'a refused mount never draws a second box');
  await first.dispose();
  const nextEditor = chat.compose(options); assert.equal(boxes(), 1);
  chat.destroy(); await nextEditor.dispose();
  assert.equal(boxes(), 0);
  assert.throws(() => alias(options), /composer unavailable/, 'a closed pane takes no composer');
});
