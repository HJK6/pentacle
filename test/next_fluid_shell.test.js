'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const { createRequire } = require('node:module');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const entry = require.resolve('../renderer/next/entry');
const entryRequire = createRequire(entry);
const laneCore = require('../pentacle-chat-core/src/services/workLanes.ts');
const { fakeMicrophone, handClock } = require('./helpers/fake_microphone');
const flush = () => new Promise(resolve => setImmediate(resolve));

function linkedQuestion(streamId, id) {
  const question = { question_id: id, title: 'Fixture question', body: 'Pick one.',
    producer_stream_id: streamId, spec_id: null, state: 'open', response_mode: 'single_choice',
    options: [{ label: 'Yes', value: 'yes' }] };
  return { notification_id: id + '-notice', producer: 'agent_question.v1', title: question.title,
    state: 'open', answer_to_stream_id: streamId, question };
}

function openShell(t, width = 1440, storedRail = null, storageUnavailable = false, configure = () => {}, wire = null) {
  const dom = new JSDOM('<main id="app"></main>', { url: 'https://fixture.invalid/next/', runScripts: 'outside-only', pretendToBeVisual: true });
  const { window } = dom;
  t.after(() => window.close());
  window.innerWidth = width;
  window.Map = Map; // CommonJS modules and the evaluated browser entry share one realm in production.
  window.fetch = async () => { throw new Error('offline shell makes no network requests'); };
  if (storedRail) window.localStorage.setItem('pentacle.next.rail', storedRail);
  if (storageUnavailable) Object.defineProperty(window, 'localStorage', {
    get() { throw new window.DOMException('Storage unavailable', 'SecurityError'); },
  });
  window.requestAnimationFrame = fn => setImmediate(fn);
  window.ResizeObserver = class { observe() {} disconnect() {} };
  if (!window.HTMLElement.prototype.setPointerCapture) {
    window.HTMLElement.prototype.setPointerCapture = function () {};
    window.HTMLElement.prototype.hasPointerCapture = function () { return false; };
  }
  const rows = [
    { stream_id: 'fixture:assistant', title: 'Fixture Assistant', assistant_display_name: 'Fixture Assistant', visibility: 'default', session_kind: 'assistant_composite' },
    ...['a','b','c'].map(id => ({ stream_id: 'fixture:'+id, title: id, visibility: 'default', session_kind: 'session', session_name: id, host: 'local', status_card: { goal: 'Goal '+id } })),
  ];
  const calls = [];
  const rendered = [];
  const activity = {};
  const elapsed = {};
  const wireDrafts = {};
  const listeners = new Set(), notify = () => { for (const fn of listeners) fn(); };
  let frame = () => {};
  let sendNowAllowed = false, sendStage = '';
  let onData;
  let ptyData = null;
  const focused = [];
  const unread = new Set(); // chats whose messages the store does not hold yet
  class Term {
    cols = 72;
    rows = 24;
    unicode = {};
    loadAddon() {}
    open(mount) { this.element = window.document.createElement('i'); mount.append(this.element); }
    attachCustomKeyEventHandler() {}
    onData(fn) { this.type = fn; }
    write(content) { this.element.textContent += content; }
    focus() { calls.push(['focus']); }
    dispose() { this.element.remove(); }
  }
  class Addon { fit() {} onContextLoss() {} }
  window.PentacleChatCore = { ...laneCore, MAX_CHAT_ATTACHMENTS: 5 };
  const sharedView = require('./fixtures/shared_chat_view.cjs').installSharedChatView(window);
  window.PentacleChatView = {
    replaceTranscriptHtml: sharedView.replaceTranscriptHtml,
    hydrateVideoAttachments: sharedView.hydrateVideoAttachments,
    renderTranscriptTimelineHtml: (id, unused, options) =>
      `<p>Transcript for ${id}</p>` + (sendStage ? `<div class="slot-chat-send-status is-${sendStage}">${sendStage === 'sending' ? 'sending…' : 'Queued'}${sendStage === 'queued' && options?.allowQueuedSendNow ?
        `<button class="slot-chat-send-now" data-stream-id="${id}" data-optimistic-id="receipt">Send now</button>`: ''}</div>` : ''),
    hydrateFileAttachments: async () => {},
  };
  window.PentacleChatStore = {
    getState: () => ({ sessions: rows, drafts: wireDrafts }), getLimits: () => [],
    subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    getTurnPhase: id => activity[id] ?? 'idle',
    getTurnState: id => ({ phase: activity[id] ?? 'idle' }),
    getWorkingElapsedMs: id => elapsed[id] ?? null,
    canSendQueuedNow: (id, oid) => id === 'fixture:a' && oid === 'receipt' && sendNowAllowed,
    sendQueuedNow: (...args) => calls.push(['queued-now', ...args]),
    // A detail that holds a message and prints as its stream, so history counts as read.
    selectSessionDetail: id => { rendered.push(id); return { transcriptItems: unread.has(id) ? [] : [{ id: 'row' }], toString: () => id }; }, applyFrame() {},
    setFocusedChatStreams: ids => focused.push([...ids]),
    sendTurn: (...args) => calls.push(['send', ...args]),
  };
  window.cc = {
    getChatStreamState: async () => ({ connected:true, sessions: rows }), promptList: async () => ({ok:true,questions:[]}),
    onChatStreamFrame(fn) { frame = fn; }, onPtyData(fn) { ptyData = fn; }, // the bridge keeps only the latest listener
    requestStreamEvents: async args => { calls.push(['history', args.streamId]); return { ok:true }; },
    createPty: async (...args) => { calls.push(['create', ...args]); return 'pty:'+args[0]; },
    killPty: async (...args) => { calls.push(['kill', ...args]); },
    exitCopyMode() {}, writePty: (...args)=>calls.push(['write', ...args]),
    chatSpawnCatalog: async () => ({ok:false,error:'test-only catalog'}),
    chatRename: async (...args) => { calls.push(['rename', ...args]); return {ok: false}; },
    chatClose: async (...args) => { calls.push(['close', ...args]); return {ok: true}; },
    getBuild: async () => window.servedBuild || null, reloadApp: () => calls.push(['reload']),
  };
  if (wire) { rows.length = 0; Object.assign(window.cc, wire); }
  configure(window);
  onData = (slot, data) => ptyData?.(slot, data);
  window.Function('require', fs.readFileSync(entry,'utf8'))(id => {
    if (id === '../web_cc') return { installWebCc() {} };
    if (id === './terminal_library') return { createTerminalLibrary(env, { onFailure }) {
      const library = { Terminal: Term, FitAddon: Addon, Unicode11Addon: Addon, WebglAddon: Addon };
      return { load: async () => { try { await window.terminalLoad?.(); } catch (error) { onFailure(); throw error; } return library; } };
    } };
    return entryRequire(id);
  });
  const $ = css => window.document.querySelector(css);
  let questionSequence = 0;
  // Layout tests use the real Questions heading callback without opening the extra seat.
  const openLinkedChat = streamId => {
    const id = `shell-chat-${++questionSequence}`;
    const notification = linkedQuestion(streamId, id);
    frame({ type: 'notification', notification });
    $('.questions-face .nq-back')?.click();
    $(`[data-testid="next-question-row-${id}"]`).click();
    $(`[data-testid="next-question-heading-${id}"]`).click();
    frame({ type: 'notification', notification: { ...notification, state: 'closed', question: { ...notification.question, state: 'closed' } } });
  };
  const choose = id => openLinkedChat('fixture:' + id);
  const newChat = () => { $('.chat-card:not([hidden]) .next-chat-title').click(); $('.popover [aria-label="New chat"]').click(); };
  return { $, window, calls, rendered, onData, choose, openLinkedChat, newChat, rows, activity, elapsed, wireDrafts, focused, unread,
    update: () => notify(),
    frame: f => frame(f),
    inventory: () => { frame({type:'session.inventory', sessions:rows}); notify(); },
    sendState: (stage, allowed) => { sendStage = stage; sendNowAllowed = allowed; notify(); },
    shown: () => [...window.document.querySelectorAll('.chat-card:not([hidden])')] };
}

// jsdom lays nothing out: give a pane in view 400 of height over 2000 of messages.
// The returned function scrolls it as a reader does, scroll event included.
function reader(shell, thread) {
  const inView = () => !thread.closest('[hidden]');
  Object.defineProperty(thread, 'clientHeight', { configurable: true, get: () => inView() ? 400 : 0 });
  Object.defineProperty(thread, 'scrollHeight', { configurable: true, get: () => inView() ? 2000 : 0 });
  return top => { thread.scrollTop = top; thread.dispatchEvent(new shell.window.Event('scroll')); };
}

function draft(shell, section, text) {
  const input = shell.$(`${section} [data-next-message]`);
  input.value = text;
  input.dispatchEvent(new shell.window.Event('input', { bubbles:true }));
  return input;
}

test('the Web rail omits Chats and Questions still opens its linked chat', async t => {
  const s = openShell(t);
  await flush();
  s.frame({ type: 'notification', notification: linkedQuestion('fixture:a', 'linked-chat') });
  s.$('button[aria-label^="Questions"]').click();
  s.$('[data-testid="next-question-heading-linked-chat"]').click();
  assert.ok(s.shown().some(card => card.querySelector('.thread-inner').dataset.streamId === 'fixture:a'));
  assert.equal(s.$('.rail .chats-button'), null);
  assert.equal(s.$('.rail [aria-label^="Chats"]'), null);
  assert.equal(s.$('.popover').hidden, true);
});

test('fluid shell uses two actual card controllers and preserves draft and scroll, but starts in thread on replacement', async t => {
  const s = openShell(t);
  await flush();
  s.choose('a'); s.choose('b');
  assert.equal(s.shown().length, 2, 'production entry actually mounts two cards');
  assert.match(s.$('[data-pane=chat] .thread-inner').textContent, /fixture:a/);
  assert.match(s.$('[data-pane=chat2] .thread-inner').textContent, /fixture:b/);
  draft(s, '[data-pane=chat]', 'A only').dispatchEvent(new s.window.KeyboardEvent('keydown', {key:'Enter',bubbles:true,cancelable:true}));
  draft(s, '[data-pane=chat2]', 'B draft').focus();
  await flush();
  assert.ok(s.calls.some(([name,id,value])=>name==='send'&&id==='fixture:a'&&value==='A only'));
  const scroll = reader(s, s.$('[data-pane=chat] .thread'));
  scroll(1600); scroll(37);
  s.$('[data-pane=chat] [aria-label=Status]').click();
  assert.equal(s.$('[data-pane=chat] .status').hidden,false);
  s.choose('c');
  assert.equal(s.$('[data-pane=chat] .thread-inner').dataset.streamId,'fixture:c');
  assert.equal(s.$('[data-pane=chat2] [data-next-message]').value,'B draft');
  s.$('[data-pane=chat2] [data-next-message]').focus();
  s.choose('a');
  assert.equal(s.$('[data-pane=chat] .status').hidden,true, 'the returning stream starts in thread mode');
  assert.equal(s.$('[data-pane=chat] .thread').scrollTop,37);
  assert.equal(s.$('[data-pane=chat2] [data-next-message]').value,'B draft');
  for (let i=0;i<2;i++) s.newChat();
  assert.equal(s.window.document.querySelectorAll('.chat-card:not([hidden]) .new-chat-host:not([hidden])').length,1);
});

test('fluid terminal controllers own two independent bridge slots and preserve the surviving terminal', async t => {
  const s = openShell(t);
  await flush();
  s.choose('a'); s.choose('b');
  assert.equal(s.shown().length,2);
  s.$('[data-pane=chat] [aria-label=Terminal]').click();
  s.$('[data-pane=chat2] [aria-label=Terminal]').click();
  for (let i=0;i<5;i++) await flush();
  assert.deepEqual(s.calls.filter(c=>c[0]==='create').map(c=>c.slice(1,3)), [[0,'a'],[1,'b']]);
  s.onData(0,'alpha'); s.onData(1,'beta');
  assert.equal(s.$('[data-pane=chat] .terminal').textContent,'alpha');
  assert.equal(s.$('[data-pane=chat2] .terminal').textContent,'beta');
  s.$('[data-pane=chat] [aria-label=Close]').click();
  await flush();
  assert.deepEqual(s.calls.filter(c=>c[0]==='kill'),[['kill',0]]);
  s.onData(1,' stays');
  assert.equal(s.$('[data-pane=chat2] .terminal').textContent,'beta stays');
});

// The Web bridge as the page sees it: a drop fails what is in flight, calls made
// while it is down wait for the next connection, and the host forgets its terminals.
function terminalLink(t) {
  let up = true, epoch = 1, down, back;
  const waiting = [], inFlight = new Set(), host = new Map(), opened = [];
  const call = run => new Promise((resolve, reject) => {
    const entry = { run: () => { if (!hold) { inFlight.delete(entry); resolve(run()); } }, reject };
    inFlight.add(entry);
    if (up) entry.run(); else waiting.push(entry);
  });
  let hold = false;
  const s = openShell(t, 1440, null, false, window => Object.assign(window.cc, {
    createPty: (slot, name) => call(() => { opened.push(name); host.set(slot, name); return `pane-${opened.length}`; }),
    killPty: slot => call(() => { host.delete(slot); }),
    onDisconnect(fn) { down = fn; }, onReconnect(fn) { back = fn; },
  }));
  return { ...s, opened, host: () => [...host],
    hold(value) { hold = value; },
    drop() {
      up = false; host.clear(); waiting.length = 0;
      for (const entry of inFlight) entry.reject(new Error('pentacle web host connection lost'));
      inFlight.clear();
      down({ epoch });
    },
    restore() { up = true; epoch++; waiting.splice(0).forEach(entry => entry.run()); back({ epoch }); },
    terminal: pane => s.$(`[data-pane=${pane}] .terminal`),
    press: (pane, label) => s.$(`[data-pane=${pane}] [aria-label=${label}]`).click() };
}
const turns = async () => { for (let i = 0; i < 8; i++) await flush(); };

test('the session list stops being current before a card ends its terminal at a drop', async t => {
  const s = terminalLink(t);
  await flush(); s.choose('a'); s.press('chat', 'Terminal'); await turns();
  s.inventory();
  const screen = s.terminal('chat').querySelector('i'), remove = screen.remove;
  let ended = 0;
  screen.remove = function () {
    ended++;
    // Against a list that still counted as current, this one would say that the chat is gone.
    s.frame({ type: 'session.inventory', sessions: s.rows.filter(row => row.session_name !== 'a') });
    remove.call(this);
  };
  s.drop(); await turns();
  assert.equal(ended, 1);
  assert.equal(s.$('[data-pane=chat]').hidden, false, 'the card stays');
  assert.match(s.terminal('chat').textContent, /^Connection lost\./);
});

test('a card takes its terminal up again before the page reads the snapshot at a reconnect', async t => {
  const s = terminalLink(t);
  await flush(); s.choose('a'); s.press('chat', 'Terminal'); await turns();
  s.drop(); await turns();
  const read = s.window.cc.getChatStreamState, seen = [];
  s.window.cc.getChatStreamState = () => { seen.push(s.terminal('chat').textContent); return read(); };
  s.restore();
  assert.deepEqual(seen, [''], 'the pane no longer says that the connection is lost');
  await turns();
  assert.deepEqual([s.opened, s.host()], [['a', 'a'], [[0, 'a']]]);
});

test('a terminal says the connection is lost and opens again once when it is back, also after a second drop', async t => {
  const s = terminalLink(t);
  await flush(); s.choose('a'); s.choose('b');
  s.press('chat', 'Terminal'); s.press('chat2', 'Terminal'); await turns();
  assert.deepEqual(s.opened, ['a', 'b']);
  for (const count of [4, 6]) {
    s.drop(); await turns();
    assert.match(s.terminal('chat').textContent, /^Connection lost\./);
    assert.deepEqual(s.host(), []);
    s.restore(); await turns();
    assert.equal(s.opened.length, count, 'each terminal is opened once per drop');
    assert.deepEqual(s.host(), [[0, 'a'], [1, 'b']]);
  }
  s.onData(0, 'alive'); s.onData(1, 'too');
  assert.equal(s.terminal('chat').textContent, 'alive');
  assert.equal(s.terminal('chat2').textContent, 'too');
});

test('a second drop before the terminal is back leaves one terminal, not an error', async t => {
  const s = terminalLink(t);
  await flush(); s.choose('a'); s.press('chat', 'Terminal'); await turns();
  s.drop(); s.hold(true); s.restore(); await turns();
  s.drop(); s.hold(false); await turns();
  assert.match(s.terminal('chat').textContent, /^Connection lost\./);
  s.restore(); await turns();
  assert.deepEqual([s.opened, s.host()], [['a', 'a'], [[0, 'a']]]);
  s.onData(0, 'alive');
  assert.equal(s.terminal('chat').textContent, 'alive');
});

test('a card closed or turned back to its thread during the drop opens no terminal, and one asked for meanwhile opens once', async t => {
  const s = terminalLink(t);
  await flush(); s.choose('a'); s.choose('b');
  s.press('chat', 'Terminal'); s.press('chat2', 'Terminal'); await turns();
  s.drop(); await turns();
  s.press('chat', 'Terminal'); s.press('chat2', 'Close'); await turns();
  assert.equal(s.terminal('chat').hidden, true);
  s.restore(); await turns();
  assert.deepEqual([s.opened, s.host()], [['a', 'b'], []]);
  s.drop(); s.press('chat', 'Terminal'); await turns();
  s.restore(); await turns();
  assert.deepEqual([s.opened, s.host()], [['a', 'b', 'a'], [[0, 'a']]]);
});

// A shell whose terminal library loads only when the test says so.
async function slowTerminal(t) {
  const loads = [];
  const s = openShell(t, 1440, null, false, window => {
    window.terminalLoad = () => new Promise((resolve, reject) => loads.push({ resolve, reject }));
    window.__PENTACLE_CONFIG__ = { buildId: 'one' };
  });
  const settle = async () => { for (let i = 0; i < 6; i++) await flush(); };
  await settle(); s.choose('a');
  s.$('[data-pane=chat] [aria-label=Terminal]').click();
  await settle();
  const called = name => s.calls.filter(call => call[0] === name);
  return { s, loads, settle, called, pane: s.$('[data-pane=chat] .terminal') };
}

test('typing and a resize while the terminal code loads are kept, and the terminal opens once', async t => {
  const { s, loads, settle, called, pane } = await slowTerminal(t);
  assert.equal(pane.hidden, false);
  assert.equal(pane.textContent, '', 'the pane is the empty terminal it already is while a session attaches');
  assert.deepEqual(called('create'), []);
  const field = pane.querySelector('textarea');
  field.focus(); field.value = 'ls\n';
  s.window.innerWidth = 1300; s.window.dispatchEvent(new s.window.Event('resize'));
  await settle();
  assert.equal(loads.length, 1, 'a layout pass does not start over');
  assert.equal(pane.querySelector('textarea').value, 'ls\n');
  loads[0].resolve(); await settle();
  assert.deepEqual(called('create'), [['create', 0, 'a', 'local', 72, 24]]);
  assert.deepEqual(called('write'), [['write', 0, 'ls\r']]);
  assert.equal(called('focus').length, 1, 'typing goes on in the terminal');
  assert.equal(pane.querySelector('textarea'), null);
});

test('a terminal whose code cannot load says so, offers a newer build and opens on the next try', async t => {
  const { s, loads, settle, called, pane } = await slowTerminal(t);
  s.window.servedBuild = { buildId: 'two' };
  loads[0].reject(new Error('Unable to open terminal')); await settle();
  assert.equal(pane.textContent, 'Unable to open terminal');
  assert.ok(s.$('.rail .update-button'));
  assert.deepEqual(called('create'), []);
  const toggle = s.$('[data-pane=chat] [aria-label=Terminal]');
  toggle.click(); toggle.click(); await settle();
  assert.equal(loads.length, 2);
  loads[1].resolve(); await settle();
  assert.equal(called('create').length, 1);
  assert.equal(pane.textContent, '');
});

test('a card put away while its terminal code loads opens nothing until it shows its terminal again', async t => {
  const { s, loads, settle, called, pane } = await slowTerminal(t);
  s.choose('b');
  const full = s.$('[data-pane=chat2] .fullscreen');
  full.click(); await settle();
  assert.equal(pane.closest('.chat-card').hidden, true);
  loads[0].resolve(); await settle();
  assert.deepEqual(called('create'), []);
  full.click(); await settle();
  assert.equal(pane.closest('.chat-card').hidden, false);
  loads[1].resolve(); await settle();
  assert.equal(called('create').length, 1, 'a card that comes back in terminal view loads it by itself');
});

for (const order of ['before', 'after']) test(`a drop while the terminal code loads leaves one live terminal when the code arrives ${order} the connection`, async t => {
  const s = terminalLink(t), loads = [];
  s.window.terminalLoad = () => new Promise(resolve => loads.push(resolve));
  await flush(); s.choose('a'); s.press('chat', 'Terminal'); await turns();
  assert.equal(loads.length, 1);
  s.drop(); await turns();
  assert.match(s.terminal('chat').textContent, /^Connection lost\./);
  if (order === 'before') { loads.forEach(done => done()); await turns(); }
  assert.match(s.terminal('chat').textContent, /^Connection lost\./, 'the code that arrives meanwhile opens nothing');
  s.restore(); await turns();
  loads.forEach(done => done()); await turns();
  assert.deepEqual([s.opened, s.host()], [['a'], [[0, 'a']]]);
  s.onData(0, 'alive');
  assert.equal(s.terminal('chat').textContent, 'alive');
});

test('a terminal asked for during a drop whose code arrives after it opens once, and a card closed meanwhile opens none', async t => {
  const s = terminalLink(t), loads = [];
  s.window.terminalLoad = () => new Promise(resolve => loads.push(resolve));
  await flush(); s.choose('a'); s.choose('b'); await turns();
  s.drop();
  s.press('chat', 'Terminal'); s.press('chat2', 'Terminal'); await turns();
  s.press('chat2', 'Close');
  s.restore(); await turns();
  loads.forEach(done => done()); await turns();
  assert.deepEqual([s.opened, s.host()], [['a'], [[0, 'a']]]);
});

test('fluid shell sidebar reads storage and mark preserves the hidden chat beneath its overlay', async t => {
  const s = openShell(t, 1440, 'top');
  await flush();
  assert.equal(s.window.document.documentElement.dataset.rail,'top');
  s.$('[aria-label=Settings]').click(); s.$('[aria-label=Left]').click();
  assert.equal(s.window.localStorage.getItem('pentacle.next.rail'),'left');
  s.choose('a'); s.choose('b');
  const mark = s.$('.rail .brand');
  mark.click();
  assert.equal(mark.getAttribute('aria-pressed'),'true');
  assert.equal(s.$('.assistant-overlay').hidden,false);
  assert.equal(s.shown().length,2);
  s.$('[aria-label="Put Fixture Assistant on the page"]').click();
  assert.equal(s.shown().length,1);
  assert.equal(s.shown()[0].querySelector('.thread-inner').dataset.streamId,'fixture:b');
});


test('returning to a chat that last used terminal starts in thread in a single card', async t => {
  const s = openShell(t, 440);
  await flush();
  s.choose('a');
  s.$('[data-pane=chat] [aria-label=Terminal]').click();
  for (let i=0;i<5;i++) await flush();
  assert.deepEqual(s.calls.filter(row => row[0]==='create').map(row => row.slice(1,3)), [[0,'a']]);
  s.choose('b');
  s.choose('a');
  for (let i=0;i<5;i++) await flush();
  assert.equal(s.$('[data-pane=chat] .terminal').hidden,true);
  assert.equal(s.$('[data-pane=chat] .thread').hidden,false);
  assert.deepEqual(s.calls.filter(row => row[0]==='create').map(row => row.slice(1,3)), [[0,'a']],
    'selecting A again did not open a second PTY');
});

test('narrow Keep puts Assistant on stage without losing the linked session', async t => {
  const s = openShell(t, 640);
  await flush();
  s.choose('a');
  s.$('.rail .brand').click();
  assert.equal(s.$('.assistant-overlay').hidden, false);
  s.$('[aria-label="Put Fixture Assistant on the page"]').click();
  assert.equal(s.$('[data-pane=assistant]').hidden, false);
  assert.equal(s.shown().length, 0);
  s.choose('a');
  assert.equal(s.shown()[0].querySelector('.thread-inner').dataset.streamId,'fixture:a');
});

test('storage denial falls back to a left rail and still starts the workspace', async t => {
  const s = openShell(t, 1440, null, true);
  await flush();
  assert.equal(s.$('html').dataset.rail, 'left');
  assert.equal(s.$('[data-pane=assistant]').hidden, false);
  s.choose('a');
  assert.equal(s.shown()[0].querySelector('.thread-inner').dataset.streamId, 'fixture:a');
});

test('the chats on screen are the store\'s focused streams and each is read once, again after it returns', async t => {
  const s = openShell(t);
  await flush();
  const reads = () => s.calls.filter(c => c[0] === 'history').map(c => c[1]);
  assert.deepEqual(s.focused.at(-1), ['fixture:assistant']);
  assert.deepEqual(reads(), ['fixture:assistant']);
  const assistantShown = () => !s.$('[data-pane=assistant]').hidden;
  s.choose('a');
  await flush();
  assert.equal(assistantShown(), true);
  assert.deepEqual(s.focused.at(-1), ['fixture:assistant', 'fixture:a']);
  s.choose('b');
  await flush();
  assert.equal(assistantShown(), false, 'two cards leave no room for the Assistant');
  assert.deepEqual(s.focused.at(-1), ['fixture:a', 'fixture:b'], 'a pane off screen is not held for it');
  s.update(); s.update();
  assert.deepEqual(reads(), ['fixture:assistant', 'fixture:a', 'fixture:b'], 'a render does not read a chat again');
  s.$('[data-pane=chat] [aria-label=Close]').click();
  await flush();
  assert.equal(s.focused.at(-1).includes('fixture:a'), false, 'a closed card releases its chat');
  assert.equal(assistantShown(), true);
  assert.equal(reads().filter(id => id === 'fixture:assistant').length, 2, 'the Assistant is read again when it returns');
  s.choose('a');
  await flush();
  assert.equal(reads().filter(id => id === 'fixture:a').length, 2, 'a chat that left the screen is read again');
  s.update();
  assert.equal(reads().filter(id => id === 'fixture:a').length, 2, 'and only once');
});

test('a chat covered by a full-screen card is released and read again when it comes back', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  await flush();
  const reads = id => s.calls.filter(c => c[0] === 'history' && c[1] === id).length;
  assert.equal(reads('fixture:a'), 1);
  s.$('[data-pane=chat2] [aria-label="Full screen"]').click();
  await flush();
  assert.equal(s.$('[data-pane=chat]').closest('.chat-card').hidden, true);
  assert.equal(s.focused.at(-1).includes('fixture:a'), false, 'the covered chat is not held for the screen');
  assert.equal(s.focused.at(-1).includes('fixture:b'), true);
  s.$('[data-pane=chat2] [aria-label="Leave full screen"]').click();
  await flush();
  assert.equal(s.focused.at(-1).includes('fixture:a'), true);
  assert.equal(reads('fixture:a'), 2, 'the chat that came back is read again');
  assert.equal(reads('fixture:b'), 1, 'the chat that stayed on screen is not');
});

test('with a store that notifies at once, a covered chat is released once and read only when it returns', async t => {
  const s = openShell(t);
  // The real store tells its subscribers inside setFocusedChatStreams.
  const pin = s.window.PentacleChatStore.setFocusedChatStreams;
  s.window.PentacleChatStore.setFocusedChatStreams = ids => { pin(ids); s.update(); };
  await flush(); s.choose('a'); s.choose('b'); await flush();
  const reads = id => s.calls.filter(c => c[0] === 'history' && c[1] === id).length;
  assert.equal(reads('fixture:a'), 1);
  const hid = s.focused.length;
  s.$('[data-pane=chat2] [aria-label="Full screen"]').click();
  await flush();
  assert.deepEqual(s.focused.slice(hid), [['fixture:b']], 'one pin change, never back to the covered chat');
  assert.equal(reads('fixture:a'), 1, 'a covered chat is not read');
  const back = s.focused.length;
  s.$('[data-pane=chat2] [aria-label="Leave full screen"]').click();
  await flush();
  assert.deepEqual(s.focused.slice(back), [['fixture:a', 'fixture:b']]);
  assert.equal(reads('fixture:a'), 2, 'read once on return');
  assert.equal(reads('fixture:b'), 1);
});

test('an earlier-messages request from before a chat switch cannot move the pane that came back', async t => {
  const s = openShell(t);
  const pending = [];
  let older = 0;
  s.window.cc.requestStreamEvents = args => {
    s.calls.push(['history', args.streamId, args.beforeDaemonSeq ?? null]);
    if (!args.beforeDaemonSeq) return Promise.resolve({ ok: true, received: 500, nextBeforeDaemonSeq: 900 });
    return new Promise(resolve => pending.push(resolve));
  };
  let shown = 0;
  const select = s.window.PentacleChatStore.selectSessionDetail;
  s.window.PentacleChatStore.selectSessionDetail = (id, options) => {
    if (id !== 'fixture:a') return select(id, options);
    shown = Math.min(120 + older, options.visibleCount);
    return { transcriptItems: Array.from({ length: shown }, (_, i) => ({ id: 'm' + i })), remainingCount: 120 + older - shown };
  };
  s.window.PentacleChatView.renderTranscriptTimelineHtml = detail => `<p>${detail?.transcriptItems?.length ?? 0} rows</p>`;
  await flush(); s.choose('a'); await flush();
  const show = id => { s.$('[data-pane=chat] .next-chat-title').click(); s.$(`.popover:not([hidden]) [data-stream-id="fixture:${id}"]`).click(); };
  const earlier = () => s.$('[data-pane=chat] .next-history-earlier');
  earlier().click();
  await flush();
  assert.equal(pending.length, 1, 'the first older page is on its way');
  show('b'); await flush();
  show('a'); await flush();
  earlier().click();
  await flush();
  assert.equal(pending.length, 2, 'the returning chat asks again');
  older = 60;
  pending[0]({ ok: true, received: 500, nextBeforeDaemonSeq: 400 });
  await flush(); await flush();
  assert.equal(shown, 120, 'the old request does not reveal rows in the new pane');
  assert.match(s.$('[data-pane=chat] .thread-inner').textContent, /Loading earlier messages/, 'the new request still shows its loading line');
  pending[1]({ ok: true, received: 500, nextBeforeDaemonSeq: 400 });
  await flush(); await flush();
  assert.equal(shown, 168, 'the request the reader is waiting on reveals 48 more');
});

test('a running time on a card showing its terminal schedules no redraws and is current when the thread returns', async t => {
  const s = openShell(t);
  await flush(); s.choose('a');
  const clock = controlClock(t, s);
  const a = s.rows[1]; a.working = true;
  s.elapsed[a.stream_id] = 7000;
  s.update();
  assert.equal(s.$('[data-pane=chat] .next-working').hidden, false, 'the time shows in the thread');
  clock.advance(5);
  s.$('[data-pane=chat] button[aria-label="Terminal"]').click();
  await flush();
  const realTimeout = s.window.setTimeout;
  const scheduled = [];
  s.window.setTimeout = (fn, ms, ...rest) => { if (fn?.name === 'paintWorking') scheduled.push(ms); return realTimeout.call(s.window, fn, ms, ...rest); };
  s.update();
  s.window.setTimeout = realTimeout;
  clock.release();
  assert.deepEqual(scheduled, [], 'the working row is hidden behind the terminal');
  assert.equal(s.$('[data-pane=chat] .next-working').hidden, true, 'no stale time is left showing beside the terminal');
  s.elapsed[a.stream_id] = 20000;
  s.$('[data-pane=chat] button[aria-label="Terminal"]').click();
  assert.equal(s.$('[data-pane=chat] .next-working-time').textContent, '20s', 'leaving the terminal brings the time up to date');
  a.working = false; s.update();
});

test('a daemon reconnect reads the open chats again even with no disconnect frame', async t => {
  const s = openShell(t);
  await flush(); s.choose('a');
  await flush();
  const reads = () => s.calls.filter(c => c[0] === 'history').map(c => c[1]);
  assert.deepEqual(reads(), ['fixture:assistant', 'fixture:a']);
  s.frame({ type: '__reconnect', generation: 1, next_generation: 2 });
  s.frame({ type: 'snapshot', connected: true, sessions: s.rows });
  await flush();
  assert.deepEqual(reads().slice(2).sort(), ['fixture:a', 'fixture:assistant']);
});

// A controlled clock for working-time tests: the paint that covers a pane comes
// a moment after its last visible paint, as it does for a reader.
function controlClock(t, s) {
  const realNow = s.window.Date.now;
  let now = realNow.call(s.window.Date);
  s.window.Date.now = () => now;
  t.after(() => { s.window.Date.now = realNow; });
  return { advance(ms) { now += ms; }, release() { s.window.Date.now = realNow; } };
}

test('a running time behind a full-screen card schedules no redraws', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  const clock = controlClock(t, s);
  const a = s.rows[1]; a.working = true;
  s.elapsed[a.stream_id] = 7000;
  s.update();
  clock.advance(5);
  s.$('[data-pane=chat2] [aria-label="Full screen"]').click();
  const realTimeout = s.window.setTimeout;
  const scheduled = [];
  s.window.setTimeout = (fn, ms, ...rest) => { if (fn?.name === 'paintWorking') scheduled.push(ms); return realTimeout.call(s.window, fn, ms, ...rest); };
  s.update();
  assert.deepEqual(scheduled, [], 'nothing on screen is counting');
  s.window.setTimeout = realTimeout;
  clock.release();
  s.$('[data-pane=chat2] [aria-label="Leave full screen"]').click();
  assert.equal(s.$('[data-pane=chat] .next-working-time').textContent, '7s', 'the time is current when the card returns');
  a.working = false; s.update();
});

test('a chat opens on its latest 120 rows and each earlier step adds 48 above the reader', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); await flush();
  const total = 300; let shown = 0;
  const select = s.window.PentacleChatStore.selectSessionDetail;
  s.window.PentacleChatStore.selectSessionDetail = (id, options) => {
    if (id !== 'fixture:a') return select(id, options);
    const count = options.visibleCount === 'all' ? total : Math.min(total, options.visibleCount);
    if (options.visibleCount !== 'all') shown = count;
    return { transcriptItems: Array.from({ length: count }, (_, i) => ({ id: 'm' + (total - count + i) })), remainingCount: total - count };
  };
  s.window.PentacleChatView.renderTranscriptTimelineHtml = detail => `<p>${detail?.transcriptItems?.length ?? 0} rows</p>`;
  const thread = s.$('[data-pane=chat] .thread');
  Object.defineProperty(thread, 'clientHeight', { configurable: true, get: () => 400 });
  Object.defineProperty(thread, 'scrollHeight', { configurable: true, get: () => shown * 20 });
  s.update();
  assert.equal(shown, 120);
  assert.match(s.$('[data-pane=chat] .thread-inner').textContent, /120 rows/);
  thread.scrollTop = 500; thread.dispatchEvent(new s.window.Event('scroll'));
  thread.scrollTop = 20; thread.dispatchEvent(new s.window.Event('scroll'));
  assert.equal(shown, 120, 'scrolling near the top does not expand history');
  thread.scrollTop = 500; thread.dispatchEvent(new s.window.Event('scroll'));
  const earlier = () => s.$('[data-pane=chat] .next-history-earlier');
  earlier().click();
  assert.equal(shown, 168, 'one step reveals 48 more');
  assert.equal(thread.scrollTop, 500 + 48 * 20, 'the rows the reader was looking at stay where they were');
  earlier().click(); earlier().click(); earlier().click();
  assert.equal(shown, total);
  assert.equal(earlier(), null, 'nothing earlier is offered once all of it is shown and the daemon has no more');
});

test('a reader who moved up keeps their place through a hidden card and a chat switch', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  const thread = s.$('[data-pane=chat] .thread');
  const scroll = reader(s, thread);
  scroll(1600); scroll(300);
  s.$('[data-pane=chat2] [aria-label="Full screen"]').click();
  assert.equal(thread.closest('.chat-card').hidden, true);
  s.sendState('sending', false);
  s.$('[data-pane=chat2] [aria-label="Leave full screen"]').click();
  assert.equal(thread.scrollTop, 300, 'the card comes back where its reader left it');
  s.sendState('queued', false);
  assert.equal(thread.scrollTop, 300, 'a message that arrived out of view did not move the reader to the end');

  const show = id => { s.$('[data-pane=chat] .next-chat-title').click(); s.$(`.popover:not([hidden]) [data-stream-id="fixture:${id}"]`).click(); };
  show('c');
  assert.equal(s.$('[data-pane=chat] .thread-inner').dataset.streamId, 'fixture:c');
  show('a');
  assert.equal(thread.scrollTop, 300, 'the returning chat opens at its saved place');
  s.sendState('sending', false);
  assert.equal(thread.scrollTop, 300, 'and stays there when the next message arrives');
  scroll(1600);
  s.sendState('queued', false);
  assert.equal(thread.scrollTop, 2000, 'a reader back at the latest message follows new ones');

  show('c'); show('a');
  s.sendState('sending', false);
  assert.equal(thread.scrollTop, 2000, 'a reader who left at the latest message still follows after the chat comes back');

  scroll(300); show('c');
  s.unread.add('fixture:a');
  show('a');
  assert.match(s.$('[data-pane=chat] .thread-inner').textContent, /Loading messages/);
  s.unread.delete('fixture:a'); s.update();
  assert.equal(thread.scrollTop, 300, 'the saved place waits for the messages it belongs to');

  const paints = s.rendered.length;
  s.window.dispatchEvent(new s.window.Event('resize'));
  assert.equal(s.rendered.length, paints, 'a resize with no place to restore repaints no transcript');
});

test('a running time steps to the next second on its own, with no new report', async t => {
  const s = openShell(t);
  await flush(); s.choose('a');
  const a = s.rows[1]; a.working = true;
  s.elapsed[a.stream_id] = 7000;
  s.update();
  const timer = () => s.$('[data-pane=chat] .next-working-time').textContent;
  assert.equal(timer(), '7s');
  await new Promise(resolve => setTimeout(resolve, 1100));
  assert.equal(timer(), '8s');
  a.working = false; s.update();
});

test('U1: the Next working time uses authoritative elapsed, then the carried start, a label or zero', async t => {
  const s = openShell(t);
  await flush(); s.choose('a');
  const a = s.rows[1]; a.working = true;
  const timer = () => s.$('[data-pane=chat] .next-working-time')?.textContent ?? '';
  s.elapsed[a.stream_id] = 3725000;
  s.update();
  assert.equal(timer(), '1h 02m', 'a real working chat renders the long time');
  for (const [ms, want] of [[7000,'7s'], [64000,'1m 04s']]) {
    s.elapsed[a.stream_id] = ms; s.update(); assert.equal(timer(), want);
  }
  delete s.elapsed[a.stream_id];
  a.working_label = '7s'; s.update(); assert.equal(timer(), '1m 04s');
  a.working = false; s.update(); assert.equal(timer(), '');
  a.working = true; s.update(); assert.equal(timer(), '7s');
  a.session_generation = 'replacement'; a.working_label = ''; s.update(); assert.equal(timer(), '0s');
  assert.equal(s.$('[data-pane=chat] .next-working').hidden, false);
});

test('U2: session, draft, and phase each work independently but the composite trusts its own state', async t => {
  const s = openShell(t);
  await flush(); s.choose('a');
  const [assistant, a] = s.rows;
  const active = key => s.$(`[data-pane=${key}] .next-working`)?.hidden === false;
  a.working = true; s.update(); assert.equal(active('chat'), true, 'inventory work shows a real status row');
  a.working = false; s.update(); assert.equal(active('chat'), false);
  s.wireDrafts[a.stream_id] = {raw: {working:true}}; s.update(); assert.equal(active('chat'), true);
  delete s.wireDrafts[a.stream_id]; s.activity[a.stream_id] = 'pending'; s.update(); assert.equal(active('chat'), true);
  assert.equal(s.$('[data-pane=chat] .next-working-time').textContent, '', 'pending alone leaves the duration blank');
  s.activity[a.stream_id] = 'working'; s.update();
  assert.equal(s.$('[data-pane=chat] .next-working-time').textContent, '0s', 'confirmed phase starts the clock');
  s.activity[a.stream_id] = 'idle'; s.update(); assert.equal(active('chat'), false);
  s.activity[assistant.stream_id] = 'working';
  s.wireDrafts[assistant.stream_id] = {raw:{working:true,working_label:'20s'}};
  s.update(); assert.equal(active('assistant'), false);
  assistant.working = true;
  s.elapsed[assistant.stream_id] = 9000;
  s.update(); assert.equal(active('assistant'), true);
  assert.equal(s.$('[data-pane=assistant] .next-working-time').textContent, '9s');
  delete s.elapsed[assistant.stream_id];
  s.update(); assert.equal(s.$('[data-pane=assistant] .next-working-time').textContent, '', 'no composite fallback');
});

test('U3: shell attention counts newly unread chats offstage and does not mark a hidden or solo-covered card seen', async t => {
  let show;
  let chats;
  const s = openShell(t, 1440, null, false, window => {
    window.pentacleShell = { version: 1, onNavigate() {}, onShowing(callback) { show = callback; },
      ready(counts) { chats = counts.chats; }, setAttention(counts) { chats = counts.chats; } };
  });
  const [assistant, a, b, c] = s.rows;
  c.last_kind = 'ASSIST'; c.last_text = 'First boot';
  await flush(); show(true); await flush(); assert.equal(chats, 0);
  s.choose('a'); s.choose('b');
  s.$('[data-pane=chat] [aria-label="Full screen"]').click();
  b.last_kind = 'ASSIST'; b.last_text = 'Behind solo'; s.update();
  assert.equal(chats, 1, 'a hidden stage card does not consume unread');
  a.last_kind = 'ASSIST'; a.last_text = 'Visible'; s.update(); assert.equal(chats, 1);
  Object.defineProperty(s.window.document, 'hidden', { configurable:true, value:true });
  s.$('[data-pane=chat] [aria-label="Leave full screen"]').click();
  assert.equal(chats, 1, 'hidden document does not consume unread');
  Object.defineProperty(s.window.document, 'hidden', { configurable:true, value:false });
  s.window.document.dispatchEvent(new s.window.Event('visibilitychange'));
  assert.equal(chats, 0);
  c.last_text = 'An unseen answer'; s.update(); assert.equal(chats, 1);
  c.last_kind = 'USER'; s.update(); assert.equal(chats, 0);
  assistant.last_kind = 'ASSIST'; assistant.last_text = 'Assistant out of view'; s.update();
  assert.equal(s.$('.brand').classList.contains('assistant-unread'), true);
  s.$('.brand').click();
  assert.equal(s.$('.brand').classList.contains('assistant-unread'), false);
});

test('unread browser fixture puts Assistant aside from either a visible or covered pane', async t => {
  const { putAssistantAside } = require('./e2e/lib/next_chat_tools_scenarios');
  const s = openShell(t, 1440);
  await flush();
  const assistant = s.$('[data-pane=assistant]');
  const context = shell => ({ session: {
    async eval(expression) { return shell.window.eval(expression); },
    async click(selector) { shell.$(selector).click(); },
    async waitFor(expression, options) { assert.equal(shell.window.eval(expression), true, options.label); },
  } });
  s.choose('a');
  assert.equal(assistant.hidden, false);
  await putAssistantAside(context(s));
  assert.equal(assistant.hidden, true);
  const covered = openShell(t, 1440);
  await flush();
  covered.choose('a'); covered.choose('b');
  assert.equal(covered.$('[data-pane=assistant]').hidden, true, 'two linked chat cards cover Assistant');
  await putAssistantAside(context(covered));
  assert.equal(covered.$('[data-pane=assistant]').hidden, true);
});

test('U4: effective model and effort appear on a chat card but not in the new form', async t => {
  const s = openShell(t);
  const [, a, b] = s.rows;
  Object.assign(a,{model:'claude-sonnet-5',effort:'low',effective_model:'claude-opus-5-5',effective_effort:'high'});
  Object.assign(b,{model:'gpt-6-sol',effort:'default'});
  await flush(); s.choose('a');
  assert.equal(s.$('[data-pane=chat] .next-chat-model')?.textContent ?? '', 'Opus 5.5 · high');
  a.effective_effort = 'default'; s.update();
  assert.equal(s.$('[data-pane=chat] .next-chat-model').textContent, 'Opus 5.5');
  s.choose('b'); assert.equal(s.$('[data-pane=chat2] .next-chat-model').textContent, '6 Sol');
  b.model = null; s.update(); assert.equal(s.$('[data-pane=chat2] .next-chat-model').hidden, true);
  s.newChat();
  assert.equal(s.$('.chat-card:has(.new-chat-host:not([hidden])) .next-chat-model').hidden, true);
});

test('U5: send decoration rechecks the capability even when transcript HTML itself did not change', async t => {
  const s = openShell(t);
  await flush(); s.choose('a');
  s.sendState('sending', false);
  const status = () => s.$('[data-pane=chat] .slot-chat-send-status');
  assert.equal(status().textContent, 'Sending', 'Next status words differ from the undecorated shared output');
  assert.equal(status().querySelectorAll('.stream i').length, 4);
  s.sendState('queued', false);
  assert.equal(status().querySelector('.slot-chat-send-now'), null);
  s.sendState('queued', true);
  const button = status().querySelector('.slot-chat-send-now');
  assert.equal(button.hidden, false);
  button.click(); assert.deepEqual(s.calls.find(r=>r[0]==='queued-now'), ['queued-now','fixture:a','receipt']);
  s.sendState('queued', false);
  assert.equal(button.isConnected, false);
  button.click(); assert.equal(s.calls.filter(r=>r[0]==='queued-now').length, 1, 'stale UI cannot dispatch');
});

test('title switching trades two sessions with draft and scroll, resetting both seats to thread', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  draft(s,'[data-pane=chat]','draft a'); draft(s,'[data-pane=chat2]','draft b');
  const scroll = reader(s, s.$('[data-pane=chat2] .thread'));
  scroll(1600); scroll(71);
  s.$('[data-pane=chat2] [aria-label=Status]').click();
  s.$('[data-pane=chat] .next-chat-title')?.click();
  const other = s.$('.popover:not([hidden]) [data-stream-id="fixture:b"]');
  assert.ok(other, 'the title opens a list for its own seat'); other.click();
  assert.equal(s.$('[data-pane=chat] .thread-inner').dataset.streamId, 'fixture:b');
  assert.equal(s.$('[data-pane=chat2] .thread-inner').dataset.streamId, 'fixture:a');
  assert.equal(s.$('[data-pane=chat] [data-next-message]').value,'draft b');
  assert.equal(s.$('[data-pane=chat2] [data-next-message]').value,'draft a');
  assert.equal(s.$('[data-pane=chat] .status').hidden,true);
  assert.equal(s.$('[data-pane=chat2] .status').hidden,true);
  assert.equal(s.$('[data-pane=chat] .thread').scrollTop,71);
});

test('rename suppresses Escape/blur saves, rejects empty names and rolls back a refusal; confirm closes the right seat', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  s.$('[data-pane=chat2] .next-chat-title').click();
  const row = id => s.$(`.next-chat-row:has([data-stream-id="fixture:${id}"])`);
  const startRename = () => {
    row('a').querySelector('.next-chat-rename').click();
    return s.$('.next-chat-edit');
  };
  const key = (el, key) => el.dispatchEvent(new s.window.KeyboardEvent('keydown',{key,bubbles:true}));
  assert.ok(row('a'), 'shared chat row is mounted');
  let input = startRename();
  assert.equal(input.selectionEnd, input.value.length);
  input.value='cancelled'; key(input,'Escape'); input.blur();
  input=startRename(); input.value='    '; input.blur();
  assert.equal(s.calls.filter(c=>c[0]==='rename').length,0);
  input=startRename(); input.value='optimistic'; key(input,'Enter');
  assert.equal(s.$('[data-pane=chat] .next-chat-title').textContent,'optimistic');
  await flush();
  assert.equal(s.$('[data-pane=chat] .next-chat-title').textContent,'a');
  assert.deepEqual(s.calls.filter(c=>c[0]==='rename'),[['rename','local','a','optimistic']]);
  row('a').querySelector('.next-chat-delete').click();
  s.$('.next-chat-cancel').click();
  assert.equal(s.calls.filter(c=>c[0]==='close').length,0);
  row('a').querySelector('.next-chat-delete').click();
  s.$('.next-chat-confirm').click(); await flush();
  assert.deepEqual(JSON.parse(JSON.stringify(s.calls.filter(c=>c[0]==='close'))),[['close','local','a',{operatorConfirm:true,force:true}]]);
  assert.equal(row('a'),null);
  assert.equal(s.$('[data-pane=chat]').hidden,true);
  assert.equal(s.$('[data-pane=chat2]').hidden,false);
});

test('an open chat renames and deletes from its header with the list rules and confirm', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  const head = pane => s.$(`[data-pane=${pane}] .card-head`);
  const key = (el, key) => el.dispatchEvent(new s.window.KeyboardEvent('keydown',{key,bubbles:true}));
  const labels = pane => [...head(pane).querySelectorAll(':scope > button:not([hidden])')].map(b => b.getAttribute('aria-label'));
  assert.deepEqual(labels('chat'), ['Status', 'Terminal', 'Rename', 'Delete', 'Full screen', 'Close'], 'Rename and Delete sit beside status, terminal, full screen and close');
  const startRename = () => { head('chat').querySelector('[aria-label=Rename]').click(); return head('chat').querySelector('.next-chat-edit'); };
  let input = startRename();
  assert.equal(input.value, 'a'); assert.equal(s.window.document.activeElement, input);
  input.value = 'cancelled'; key(input, 'Escape'); input.blur();
  assert.equal(head('chat').querySelector('.next-chat-edit'), null, 'Escape restores the title');
  assert.equal(s.$('[data-pane=chat] .next-chat-title').hidden, false);
  input = startRename(); input.value = '   '; input.blur();
  assert.equal(s.calls.filter(c => c[0] === 'rename').length, 0, 'an empty or cancelled name is not saved');
  input = startRename(); input.value = 'from header'; key(input, 'Enter');
  assert.equal(s.$('[data-pane=chat] .next-chat-title').textContent, 'from header', 'the new name shows at once');
  await flush();
  assert.deepEqual(s.calls.filter(c => c[0] === 'rename'), [['rename', 'local', 'a', 'from header']]);
  head('chat').querySelector('[aria-label=Delete]').click();
  assert.equal(head('chat').querySelector('.next-chat-question').textContent, 'Delete chat?');
  assert.equal(s.window.document.activeElement, head('chat').querySelector('.next-chat-cancel'), 'the confirm takes focus on Cancel');
  head('chat').querySelector('.next-chat-cancel').click();
  assert.equal(s.calls.filter(c => c[0] === 'close').length, 0, 'Cancel closes nothing');
  assert.equal(head('chat').querySelector('.next-chat-question'), null);
  assert.deepEqual(labels('chat'), ['Status', 'Terminal', 'Rename', 'Delete', 'Full screen', 'Close'], 'Cancel restores every header control');
  assert.equal(s.window.document.activeElement, head('chat').querySelector('[aria-label=Delete]'), 'Cancel returns focus to Delete');
  head('chat').querySelector('[aria-label=Delete]').click();
  head('chat').querySelector('.next-chat-confirm').click(); await flush();
  assert.deepEqual(JSON.parse(JSON.stringify(s.calls.filter(c => c[0] === 'close'))), [['close', 'local', 'a', {operatorConfirm: true, force: true}]]);
  assert.equal(s.$('[data-pane=chat]').hidden, true, 'the deleted chat leaves the screen');
  assert.equal(s.$('[data-pane=chat2]').hidden, false, 'the other chat stays');
});

test('a chat closed elsewhere leaves the screen; the other card stays', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  const shown = id => [...s.window.document.querySelectorAll('.chat-card:not([hidden]) .thread-inner')].map(el => el.dataset.streamId).includes(id);
  assert.ok(shown('fixture:a') && shown('fixture:b'));
  s.inventory(); await flush();
  assert.ok(shown('fixture:a') && shown('fixture:b'), 'an unchanged inventory closes nothing');
  const a = s.rows.findIndex(row => row.stream_id === 'fixture:a');
  const [removed] = s.rows.splice(a, 1);
  s.inventory(); await flush();
  assert.ok(!shown('fixture:a'), 'a chat that drops out of the open inventory closes its card');
  assert.ok(shown('fixture:b'), 'the other chat stays');
  s.rows.splice(a, 0, removed);
  s.choose('a');
  assert.ok(shown('fixture:a') && shown('fixture:b'));
  s.rows.find(row => row.stream_id === 'fixture:b').status = 'closed';
  s.inventory(); await flush();
  assert.ok(!shown('fixture:b'), 'a chat whose row says closed closes its card');
  assert.ok(shown('fixture:a'));
  assert.equal(s.calls.filter(c => c[0] === 'close').length, 0, 'closing the card sends no close of its own');
});

test('a chat missing after a reconnect or in a snapshot is a new view, not a close', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  const shown = id => [...s.window.document.querySelectorAll('.chat-card:not([hidden]) .thread-inner')].map(el => el.dataset.streamId).includes(id);
  s.inventory(); await flush();
  const others = s.rows.filter(row => row.stream_id !== 'fixture:a');
  s.frame({ type: '__reconnect', generation: 1, next_generation: 2 });
  s.frame({ type: 'session.inventory', sessions: others }); s.update(); await flush();
  assert.ok(shown('fixture:a'), 'the first inventory on a new connection may have a different scope');
  s.frame({ connected: false, error: 'Stream disconnected' });
  s.frame({ type: 'session.inventory', sessions: others }); s.update(); await flush();
  assert.ok(shown('fixture:a'), 'nor after a disconnect');
  s.frame({ type: 'snapshot', sessions: others }); s.update(); await flush();
  assert.ok(shown('fixture:a'), 'a snapshot starts a fresh view');
  s.frame({ type: 'session.inventory', sessions: s.rows }); await flush();
  s.frame({ type: 'session.inventory', sessions: others }); s.update(); await flush();
  assert.ok(!shown('fixture:a'), 'two inventories on one connection still close it');
});

test('the Assistant overlay covering a card cancels its Delete question', async t => {
  const s = openShell(t, 900);
  await flush(); s.choose('a'); s.choose('b');
  const seat = [...s.window.document.querySelectorAll('.chat-card')].find(c => c.querySelector('.thread-inner').dataset.streamId === 'fixture:a').dataset.pane;
  s.$(`[data-pane=${seat}] .card-head [aria-label=Delete]`).click();
  assert.ok(s.$(`[data-pane=${seat}] .next-chat-question`), 'Delete is armed');
  s.$('.rail .brand').click();
  assert.equal(s.$('.assistant-overlay').hidden, false, 'the Assistant overlay covers the card');
  s.$('.rail .brand').click();
  assert.ok(!s.$('.assistant-overlay') || s.$('.assistant-overlay').hidden, 'the overlay is dismissed');
  assert.equal(s.$(`[data-pane=${seat}] .next-chat-question`), null, 'the question did not survive coverage');
  assert.equal(s.$(`[data-pane=${seat}] .card-head [aria-label=Delete]`).hidden, false, 'Delete is offered again');
  assert.equal(s.calls.filter(c => c[0] === 'close').length, 0);
});

test('after a populated or sessionless snapshot the first inventory omission keeps the card; a real close does not', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  const shown = id => [...s.window.document.querySelectorAll('.chat-card:not([hidden]) .thread-inner')].map(el => el.dataset.streamId).includes(id);
  const others = () => s.rows.filter(row => row.stream_id !== 'fixture:a');
  for (const snapshot of [{ type: 'snapshot', connected: true, sessions: s.rows }, { type: 'snapshot', connected: true }]) {
    s.inventory(); await flush();
    s.frame(snapshot); s.update(); await flush();
    s.frame({ type: 'session.inventory', sessions: others() }); s.update(); await flush();
    assert.ok(shown('fixture:a') && shown('fixture:b'),
      (snapshot.sessions ? 'a populated' : 'a sessionless') + ' snapshot does not let the first omission close an open card');
  }
  s.frame({ type: 'session.inventory', sessions: s.rows }); await flush();
  s.frame({ type: 'session.inventory', sessions: others() }); s.update(); await flush();
  assert.ok(!shown('fixture:a'), 'two comparable inventories still close the dropped chat');
  assert.ok(shown('fixture:b'), 'and only that chat');
  assert.equal(s.calls.filter(c => c[0] === 'close').length, 0);
});

test('full screen and leaving it use different icons', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  const full = () => s.$('[data-pane=chat2] .fullscreen');
  const enter = full().innerHTML;
  full().click();
  assert.equal(full().getAttribute('aria-label'), 'Leave full screen');
  assert.notEqual(full().innerHTML, enter, 'leaving full screen has its own icon');
  full().click();
  assert.equal(full().getAttribute('aria-label'), 'Full screen');
  assert.equal(full().innerHTML, enter);
});

test('a card that switches to the new-chat form hides Rename and Delete', async t => {
  const s = openShell(t);
  await flush(); s.choose('a');
  const control = label => s.$(`[data-pane=chat] .card-head [aria-label=${label}]`);
  const shown = label => !!control(label) && !control(label).hidden;
  assert.ok(shown('Rename') && shown('Delete'), 'an open chat offers both');
  s.$('[data-pane=chat] .next-chat-title').click(); s.$('.popover .next-chat-new').click();
  assert.ok(s.$('[data-pane=chat] .new-chat-host') && !s.$('[data-pane=chat] .new-chat-host').hidden, 'the same card shows the new-chat form');
  assert.ok(!shown('Rename') && !shown('Delete'), 'the new-chat form offers neither');
});

test('a Delete question does not outlive full screen or coverage, and Escape answers it', async t => {
  const s = openShell(t);
  await flush(); s.choose('a'); s.choose('b');
  const key = (el, key) => el.dispatchEvent(new s.window.KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
  const question = pane => s.$(`[data-pane=${pane}] .next-chat-question`);
  const shown = (pane, label) => { const b = s.$(`[data-pane=${pane}] .card-head [aria-label="${label}"]`); return !!b && !b.hidden; };
  s.$('[data-pane=chat] .card-head [aria-label=Delete]').click();
  assert.ok(question('chat'));
  s.$('[data-pane=chat2] [aria-label="Full screen"]').click();
  s.$('[data-pane=chat2] [aria-label="Leave full screen"]').click();
  assert.equal(question('chat'), null, 'covering the card dismisses its question');
  assert.ok(shown('chat', 'Full screen') && shown('chat', 'Close') && shown('chat', 'Delete'), 'and restores its controls');
  s.$('[data-pane=chat] [aria-label="Full screen"]').click();
  s.$('[data-pane=chat] .card-head [aria-label=Delete]').click();
  key(s.$('[data-pane=chat] .next-chat-cancel'), 'Escape');
  assert.equal(question('chat'), null, 'Escape answers the question');
  assert.ok(shown('chat', 'Leave full screen'), 'and does not also leave full screen');
  assert.equal(s.calls.filter(c => c[0] === 'close').length, 0);
});

test('U1 Settings applies an exact shared width, keeps focus during renders and restores invalid input', async t => {
  const s = openShell(t, 1440, null, false, window => window.localStorage.setItem('pentacle.next.read', '640'));
  await flush();
  const root = s.$('html');
  assert.equal(root.style.getPropertyValue('--read'), '640px', 'a stored width reaches the live workspace');
  s.$('[aria-label=Settings]').click();
  const field = s.$('#next-text-width');
  const slider = s.$('.next-width-slider');
  assert.equal(field.value, '640');
  assert.equal(field.maxLength, 4);
  field.focus();
  assert.ok(root.classList.contains('next-read-guides'));
  const input = (el, text) => { el.value = text; el.dispatchEvent(new s.window.Event('input', {bubbles:true})); };
  input(field, '905');
  assert.equal(root.style.getPropertyValue('--read'), '905px');
  assert.equal(s.window.localStorage.getItem('pentacle.next.read'), '905');
  s.update();
  assert.equal(s.window.document.activeElement, field);
  input(field, '12a'); assert.equal(root.style.getPropertyValue('--read'), '905px');
  field.blur(); assert.equal(field.value, '905');
  assert.ok(!root.classList.contains('next-read-guides'));
  slider.focus(); input(slider, '1200');
  assert.equal(field.value, '1200');
  assert.equal(root.style.getPropertyValue('--read'), '1200px');
  input(field, '2400');
  assert.equal(slider.value, '1200');
  assert.equal(slider.getAttribute('aria-valuetext'), '1200 pixels');
  assert.equal(field.value, '2400');
  s.$('[aria-label=Settings]').click();
  assert.ok(!root.classList.contains('next-read-guides'));
});

test('U2 Settings lists named physical microphones, preserves a sole selected mic and falls back on device loss', async t => {
  const d = (deviceId,label) => ({kind:'audioinput',deviceId,label});
  const alias = d('default','Default');
  const one = d('a','Input A'), two = d('b','Input B'), three = d('c','Input C');
  let devices = [alias, one, two];
  let target, selectionFailure;
  const requests = [];
  const s = openShell(t, 1440, null, false, window => {
    Object.defineProperty(window,'isSecureContext',{value:true});
    target = new window.EventTarget();
    target.enumerateDevices = async () => devices;
    target.getUserMedia = async opts => {
      requests.push(JSON.parse(JSON.stringify(opts)));
      throw new window.DOMException('Fixture, no capture', selectionFailure || 'NotAllowedError');
    };
    Object.defineProperty(window.navigator,'mediaDevices',{value:target});
    window.localStorage.setItem('pentacle.next.mic','b');
  });
  const store = s.window.localStorage;
  await flush(); s.choose('a'); s.$('[aria-label=Settings]').click();
  const current = () => s.$('.next-mic-choice')?.firstElementChild.textContent ?? '';
  assert.equal(current(), 'Input B', 'a saved microphone restores as a concrete choice');
  s.$('.next-mic-choice').click();
  assert.deepEqual([...s.window.document.querySelectorAll('.next-mic-options button')].map(el=>el.textContent),
    ['System default','Input A','Input B']);
  s.$('[aria-label=Settings]').click();
  const record = async pane => {
    s.$(`[data-pane=${pane}] [data-next-mic]`).click();
    await flush(); await flush();
  };
  await record('chat'); await record('assistant');
  assert.deepEqual(requests, [{audio:{deviceId:{exact:'b'}}},{audio:{deviceId:{exact:'b'}}}]);
  assert.equal(store.getItem('pentacle.next.mic'),'b', 'permission refusal is not unplugging');
  const updateDevices = async rows => { devices=rows; target.dispatchEvent(new s.window.Event('devicechange')); await flush(); };
  await updateDevices([alias, d('b','')]);
  s.$('[aria-label=Settings]').click();
  assert.equal(s.$('.next-mic-setting').hidden,true);
  assert.equal(store.getItem('pentacle.next.mic'),'b');
  s.$('[aria-label=Settings]').click();
  await record('chat');
  assert.deepEqual(requests.at(-1),{audio:{deviceId:{exact:'b'}}});
  selectionFailure='NotFoundError';
  await record('chat');
  assert.equal(store.getItem('pentacle.next.mic'),null);
  await updateDevices([alias,one,three]);
  s.$('[aria-label=Settings]').click();
  assert.equal(current(),'System default');
  s.$('[aria-label=Settings]').click();
  await record('assistant');
  assert.deepEqual(requests.at(-1),{audio:true});
});


test('only the title chat list opts into the narrow scrollbar', async t => {
  const s=openShell(t);
  await flush();
  const popover=s.$('.popover');
  s.choose('a');
  s.$('[data-pane=chat] .next-chat-title').click();
  assert.ok(popover.classList.contains('next-chat-list-popover'));
  s.$('[aria-label=Settings]').click();
  assert.equal(popover.classList.contains('next-chat-list-popover'),false);
  const limits=s.$('[aria-label="Limits and machines"]');
  limits.click();
  try { assert.equal(popover.classList.contains('next-chat-list-popover'),false); }
  finally { limits.click(); }
});

test('the rail reads the assistant, Threads, Atlas, Dashboards and Questions, and Atlas draws the phone star map', async t => {
  const s = openShell(t);
  await flush();
  const controls = [...s.window.document.querySelectorAll('.rail button')];
  assert.deepEqual(controls.map(button => button.getAttribute('aria-label')),
    [s.rows[0].assistant_display_name, 'Threads', 'Atlas', 'Dashboards', 'Questions', 'Limits and machines', 'Settings']);
  assert.ok(controls.every(button => !button.hasAttribute('tabindex')), 'Tab follows the DOM order');
  assert.ok(controls.every(button => !/lanes/i.test(button.getAttribute('aria-label')) && !/lanes/i.test(button.title)), 'no rail control is named Lanes');
  const atlas = s.$('.rail [aria-label="Atlas"]');
  assert.equal(atlas.title, 'Atlas');
  const svg = atlas.querySelector('svg');
  assert.deepEqual(Object.fromEntries([...svg.attributes].map(a => [a.name, a.value])), {
    width: '22', height: '22', viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
    'stroke-width': '2', 'stroke-linecap': 'round', 'stroke-linejoin': 'round',
  });
  assert.deepEqual([...svg.children].map(child => child.tagName.toLowerCase()), ['path', 'circle', 'circle', 'circle', 'circle', 'circle']);
  assert.deepEqual([...svg.querySelectorAll('path')].map(path => path.getAttribute('d')), ['M4 16l5-9 6 6 5-9M15 13l4 7']);
  assert.deepEqual([...svg.querySelectorAll('circle')].map(c => ['cx', 'cy', 'r', 'fill'].map(name => c.getAttribute(name))), [
    ['4', '16', '1.5', 'currentColor'], ['9', '7', '1.5', 'currentColor'], ['15', '13', '1.5', 'currentColor'],
    ['20', '4', '1', 'currentColor'], ['19', '20', '1', 'currentColor'],
  ]);
});

test('a newer build on the host adds one rail control that reloads, and only while it is newer', async t => {
  const s = openShell(t, 1440, null, false, window => {
    window.__PENTACLE_CONFIG__ = { buildId: 'one' };
    window.servedBuild = { buildId: 'one' };
  });
  const look = async () => { s.window.document.dispatchEvent(new s.window.Event('visibilitychange')); await flush(); await flush(); };
  const names = () => [...s.window.document.querySelectorAll('.rail-button')].map(button => button.getAttribute('aria-label'));
  const normal = [s.rows[0].assistant_display_name, 'Threads', 'Atlas', 'Dashboards', 'Questions', 'Limits and machines', 'Settings'];
  await look();
  assert.equal(s.$('.update-button'), null, 'a page on the served build shows nothing');
  assert.deepEqual(names(), normal);

  s.window.servedBuild = { buildId: 'two' };
  await look();
  const update = s.$('.rail .update-button');
  assert.ok(update, 'the page notices the newer build when it becomes visible');
  assert.equal(update.getAttribute('aria-label'), 'Load the latest version');
  assert.equal(update.nextElementSibling.getAttribute('aria-label'), 'Limits and machines', 'it sits above Limits');
  assert.deepEqual(names(), [...normal.slice(0, -2), 'Load the latest version', ...normal.slice(-2)]);
  assert.ok(!s.calls.some(call => call[0] === 'reload'), 'nothing reloads by itself');
  update.click();
  assert.deepEqual(s.calls.filter(call => call[0] === 'reload'), [['reload']]);

  s.window.servedBuild = { buildId: 'one' };
  await look();
  assert.equal(s.$('.update-button'), null, 'a host rolled back to this build withdraws it');
  assert.deepEqual(names(), normal);
});


test('real bridge mismatch reaches open and late tabs and clears after compatible handshake', async t => {
  const { EventEmitter } = require('node:events');
  const Module = require('node:module');
  const { createCcHandlers, createCollector } = require('../main/cc_handlers');
  const { createWsBridge } = require('../server/ws_bridge');
  class Socket extends EventEmitter {
    static OPEN = 1; static instances = [];
    constructor() { super(); this.readyState = 1; this.sent = []; Socket.instances.push(this); }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    terminate() { this.readyState = 3; }
    ping() {}
  }
  const clientPath = require.resolve('../main/chat_stream_client');
  delete require.cache[clientPath];
  const original = Module._load;
  Module._load = function(name, parent, isMain) { return name === 'ws' ? Socket : original.call(this, name, parent, isMain); };
  let client;
  try { client = require(clientPath); } finally { Module._load = original; }
  client._readToken = () => '';
  t.after(() => client.destroy());
  const CONFIG = { chatStream: { url: 'fixture' } };
  const collector = createCollector();
  const stop = createCcHandlers({ CONFIG, chatStreamClient:client }).register(collector);
  t.after(() => stop());
  const bridge = createWsBridge({table:collector.table});
  const hostSource = fs.readFileSync(require.resolve('../server/index'), 'utf8');
  const start = hostSource.indexOf('  if (CONFIG.chatStream?.url) {');
  const end = hostSource.indexOf('\n  }', start);
  assert.ok(start >= 0 && end > start);
  Function('CONFIG', 'chatStreamClient', 'bridge', 'localPair', hostSource.slice(start, end + 4))(CONFIG, client, bridge, undefined);
  const tab = () => {
    let listener = () => {};
    const receiver = { send(raw) { const message = JSON.parse(raw); if (message.event === 'chat-stream:frame') listener(message.args[0]); } };
    bridge.addSocket(receiver);
    const wire = { getChatStreamState: async () => collector.table['chat-stream:get-state'].handler(), onChatStreamFrame(fn) { listener = fn; } };
    return openShell(t, 390, null, false, () => {}, wire);
  };
  const first = tab(); await flush();
  for (const [version, copy] of [
    [3, 'Your daemon requires a newer version of Pentacle Web. Update Pentacle Web.'],
    [1, 'Pentacle Web requires a newer version of your daemon. Update the daemon.'],
  ]) {
    let socket = Socket.instances.at(-1); socket.emit('open');
    socket.emit('message', JSON.stringify({type:'welcome', min_protocol_version:version, max_protocol_version:version}));
    assert.equal(socket.sent.length, 0);
    assert.ok(first.window.document.body.textContent.includes(copy));
    const late = tab(); await flush();
    assert.ok(late.window.document.body.textContent.includes(copy));
    client._connect(); socket = Socket.instances.at(-1); socket.emit('open');
    socket.emit('message', JSON.stringify({type:'welcome', min_protocol_version:2, max_protocol_version:2}));
    socket.emit('message', JSON.stringify({type:'snapshot', sessions:[], events:[]}));
    assert.ok(!first.window.document.body.textContent.includes(copy));
    assert.ok(!late.window.document.body.textContent.includes(copy));
    client._connect();
  }
});

test('chat copy writes the selected card id and Assistant can toggle full screen', async t => {
  let copied;
  const s = openShell(t, 1440, null, false, window => {
    window.__PENTACLE_CONFIG__ = { hostIds: ['local', 'other'] };
  });
  s.window.cc.writeClipboard = async value => { copied = value; };
  await flush(); s.choose('a');
  const card = s.$('[data-pane=chat]');
  const copy = card.querySelector('.next-chat-copy');
  assert.equal(copy.getAttribute('aria-label'), 'Copy agent ID');
  copy.click(); await flush();
  assert.equal(copied, 'fixture:a'); assert.equal(copy.getAttribute('aria-label'), 'Copied');
  assert.equal(copy.querySelector('path').getAttribute('d'),'M5 12.5l4.5 4.5L19 7.5');
  const assistant = s.$('[data-pane=assistant]');
  assistant.querySelector('[aria-label="Full screen"]').click();
  assert.equal(card.hidden, true);
  assistant.querySelector('[aria-label="Leave full screen"]').click();
  assert.equal(card.hidden, false);
});

test('copy feedback belongs to the card selection and ignores a late write', async t => {
  const writes = []; let settle;
  const s = openShell(t);
  s.window.cc.writeClipboard = id => { writes.push(id); return new Promise(resolve => { settle = resolve; }); };
  await flush(); s.choose('a');
  const copy = s.$('[data-pane=chat] .next-chat-copy');
  copy.click(); copy.click(); assert.deepEqual(writes, ['fixture:a']);
  s.$('[data-pane=chat] .next-chat-title').click();
  s.$('.popover:not([hidden]) [data-stream-id="fixture:b"]').click();
  assert.equal(copy.getAttribute('aria-label'), 'Copy agent ID');
  s.$('[data-pane=chat] .next-chat-title').click();
  s.$('.popover:not([hidden]) [data-stream-id="fixture:a"]').click();
  assert.equal(copy.getAttribute('aria-label'), 'Copy agent ID');
  settle(); await flush();
  assert.equal(copy.getAttribute('aria-label'), 'Copy agent ID');
});

test('machine marks use the product sigils and react to a newly known host', async t => {
  const esbuild = require('esbuild');
  const bundle = esbuild.buildSync({ entryPoints:[require.resolve('../renderer/src/cosmic_components_entry.ts')], bundle:true, format:'iife', platform:'browser', write:false }).outputFiles[0].text;
  const s = openShell(t, 1440, null, false, window => { window.__PENTACLE_CONFIG__ = { hostIds:['local'], hostColors:{ local:'forest-green', other:'red' } }; window.eval(bundle); });
  await flush(); s.choose('a');
  let mark = s.$('[data-pane=chat] .next-chat-machine'); assert.equal(mark.hidden, true);
  s.frame({type:'hosts.stats', hosts:{local:{},other:{}}});
  mark = s.$('[data-pane=chat] .next-chat-machine'); assert.equal(mark.hidden, false);
  assert.equal(mark.getAttribute('aria-label'),'Local'); assert.equal(mark.style.color,'');
  const shape = svg => [...svg.querySelectorAll('*')].map(el => [el.localName, ...[...el.attributes].map(a=>[a.name,a.value])]);
  assert.deepEqual(shape(mark.querySelector('svg')), shape(s.window.PentacleCosmic.machineSigil('djinni',{size:22,color:'currentColor'})));
  s.rows.find(row=>row.stream_id==='fixture:b').host='other'; s.update(); s.choose('b');
  const second=s.$('[data-pane=chat2] .next-chat-machine svg');
  assert.deepEqual(shape(second),shape(s.window.PentacleCosmic.machineSigil('sun',{size:22,color:'currentColor'})));
  assert.notDeepEqual(shape(second),shape(mark.querySelector('svg')));
  s.frame({type:'hosts.stats',hosts:{local:{}}});
  s.rows.find(row=>row.stream_id==='fixture:b').host='local'; s.update();
  assert.equal(mark.hidden,true);
});

test('copy feedback is isolated per card and recovers after a refused write', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const s=openShell(t); const writes=[];
  s.window.cc.writeClipboard=async id=>{writes.push(id); if(id==='fixture:b') throw Error('refused');};
  await flush(); s.choose('a'); s.choose('b');
  const a=s.$('[data-pane=chat] .next-chat-copy'), b=s.$('[data-pane=chat2] .next-chat-copy');
  a.click(); b.click(); await flush();
  assert.deepEqual(writes,['fixture:a','fixture:b']);
  assert.equal(a.getAttribute('aria-label'),'Copied'); assert.equal(b.getAttribute('aria-label'),'Copy failed');
  assert.equal(s.$('.popover').hidden,true);
  t.mock.timers.tick(1199);
  assert.equal(a.getAttribute('aria-label'),'Copied'); assert.equal(b.getAttribute('aria-label'),'Copy failed');
  t.mock.timers.tick(1);
  assert.equal(a.getAttribute('aria-label'),'Copy agent ID'); assert.equal(b.getAttribute('aria-label'),'Copy agent ID');
});

test('copy is hidden while renaming or creating and stays during delete confirmation', async t => {
  const s=openShell(t); await flush(); s.choose('a');
  const card=s.$('[data-pane=chat]'); const copy=card.querySelector('.next-chat-copy');
  card.querySelector('[aria-label="Rename"]').click(); assert.equal(copy.hidden,true);
  card.querySelector('.next-chat-edit').dispatchEvent(new s.window.KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  assert.equal(copy.hidden,false);
  card.querySelector('[aria-label="Delete"]').click(); assert.equal(copy.hidden,false);
  card.querySelector('.next-chat-cancel').click();
  card.querySelector('.next-chat-title').click(); s.$('.popover .next-chat-new').click();
  assert.equal(copy.hidden,true); assert.equal(card.querySelector('.next-chat-machine').hidden,true);
});

test('copying again during feedback writes again and restarts its timer', async t => {
  t.mock.timers.enable({apis:['setTimeout']}); const s=openShell(t); const calls=[];
  s.window.cc.writeClipboard=async value=>{calls.push(value);}; await flush(); s.choose('a');
  const copy=s.$('[data-pane=chat] .next-chat-copy'); copy.click(); await flush();
  t.mock.timers.tick(600); copy.click(); await flush();
  assert.deepEqual(calls,['fixture:a','fixture:a']); t.mock.timers.tick(600);
  assert.equal(copy.getAttribute('aria-label'),'Copied'); t.mock.timers.tick(600);
  assert.equal(copy.getAttribute('aria-label'),'Copy agent ID');
});

test('the same corrected delete drawing is used in the head and title chat list', async t => {
  const s=openShell(t);await flush();s.choose('a');
  const expected='M4.5 6.5h15M9.5 6.5V5A1.5 1.5 0 0 1 11 3.5h2A1.5 1.5 0 0 1 14.5 5v1.5M6.5 6.5l.8 11.7a2 2 0 0 0 2 1.8h5.4a2 2 0 0 0 2-1.8l.8-11.7M10.2 10.5v5.5M13.8 10.5v5.5';
  assert.equal(s.$('[data-pane=chat] [aria-label="Delete"] path').getAttribute('d'),expected);
  s.$('[data-pane=chat] .next-chat-title').click();
  assert.equal(s.$('.popover .next-chat-delete path').getAttribute('d'),expected);
});

test('a chat with no identifiable host has no machine mark', async t => {
  const s=openShell(t,1440,null,false,window=>{window.__PENTACLE_CONFIG__={hostIds:['local','other']};});
  await flush();const row=s.rows.find(x=>x.stream_id==='fixture:a');row.stream_id='unknown';delete row.host;s.update();
  s.openLinkedChat('unknown');
  assert.equal(s.$('[data-pane=chat] .next-chat-machine').hidden,true);
});

test('chat switch restores a visible keyed row after the pane reflows', async t => {
  const s=openShell(t); await flush(); s.choose('a');
  const thread=s.$('[data-pane=chat] .thread'); let scale=1;
  Object.defineProperty(thread,'clientHeight',{configurable:true,get:()=>400});
  Object.defineProperty(thread,'scrollHeight',{configurable:true,get:()=>3000});
  thread.getBoundingClientRect=()=>({top:100,bottom:500,width:500,height:400,left:0,right:500});
  const native=s.window.Element.prototype.getBoundingClientRect;
  s.window.Element.prototype.getBoundingClientRect=function() {
    if (this.hasAttribute('data-transcript-key')) {
      const top=100+Number(this.dataset.y)*scale-thread.scrollTop;
      return {top,bottom:top+150,width:400,height:150,left:0,right:400};
    }
    return native.call(this);
  };
  s.window.PentacleChatView.renderTranscriptTimelineHtml=detail=>`<div data-transcript-key="row-one" data-y="0">one</div><div data-transcript-key="row-two" data-y="400">two</div><div data-transcript-key="row-three" data-y="800">three</div>`;
  s.update();thread.scrollTop=300;thread.dispatchEvent(new s.window.Event('scroll'));
  const show=id=>{s.$('[data-pane=chat] .next-chat-title').click();s.$(`.popover:not([hidden]) [data-stream-id="fixture:${id}"]`).click();};
  show('b');scale=2;show('a');
  assert.equal(thread.scrollTop,700,'row two keeps its 100 px viewport offset');
});

test('an unavailable saved row falls back once to the old offset', async t => {
  const s=openShell(t);await flush();s.choose('a'); const thread=s.$('[data-pane=chat] .thread');let absent=false, max=2600, currentTop=0;
  Object.defineProperty(thread,'clientHeight',{configurable:true,get:()=>400});Object.defineProperty(thread,'scrollHeight',{configurable:true,get:()=>max+400});
  Object.defineProperty(thread,'scrollTop',{configurable:true,get:()=>currentTop,set:value=>{currentTop=Math.max(0,Math.min(max,value));}});
  thread.getBoundingClientRect=()=>({top:100,bottom:500,width:500,height:400,left:0,right:500});
  const native=s.window.Element.prototype.getBoundingClientRect;
  s.window.Element.prototype.getBoundingClientRect=function(){if(this.hasAttribute('data-transcript-key')){const top=100+400-thread.scrollTop;return {top,bottom:top+150,width:400,height:150,left:0,right:400};}return native.call(this);};
  s.window.PentacleChatView.renderTranscriptTimelineHtml=()=>absent?'<p>row expired</p>':'<div data-transcript-key="survivor">row</div>';
  s.update();thread.scrollTop=300;thread.dispatchEvent(new s.window.Event('scroll'));
  const show=id=>{s.$('[data-pane=chat] .next-chat-title').click();s.$(`.popover:not([hidden]) [data-stream-id="fixture:${id}"]`).click();};
  show('b');absent=true;max=200;show('a');assert.equal(thread.scrollTop,200,'missing key uses the old offset clamped to the new bounds');
  thread.scrollTop=50;thread.dispatchEvent(new s.window.Event('scroll'));absent=false;s.update();
  assert.equal(thread.scrollTop,50,'a later repaint does not consume the saved place again');
});

test('the protected Assistant host and a local alias do not create a second machine', async t => {
  const s=openShell(t,1440,null,false,window=>{window.__PENTACLE_CONFIG__={hostIds:['local'],chatStream:{localHost:'primary',hostMap:{local:'primary',alias:'primary'}}};});
  await flush();s.rows[0].host='other';s.rows.find(row=>row.stream_id==='fixture:a').host='alias';s.update();s.choose('a');
  assert.equal(s.$('[data-pane=chat] .next-chat-machine').hidden,true);
});

test('a tall message spanning the viewport remains anchored after reflow', async t => {
  const s=openShell(t);await flush();s.choose('a');const thread=s.$('[data-pane=chat] .thread');let scale=1;
  Object.defineProperty(thread,'clientHeight',{configurable:true,get:()=>400});Object.defineProperty(thread,'scrollHeight',{configurable:true,get:()=>3000});
  thread.getBoundingClientRect=()=>({top:100,bottom:500,width:500,height:400,left:0,right:500});
  const native=s.window.Element.prototype.getBoundingClientRect;
  s.window.Element.prototype.getBoundingClientRect=function(){if(this.hasAttribute('data-transcript-key')){const top=100+200*scale-thread.scrollTop;return {top,bottom:top+1000,width:400,height:1000,left:0,right:400};}return native.call(this);};
  s.window.PentacleChatView.renderTranscriptTimelineHtml=()=>'<div data-transcript-key="tall">long message</div>';
  s.update();thread.scrollTop=300;thread.dispatchEvent(new s.window.Event('scroll'));
  const show=id=>{s.$('[data-pane=chat] .next-chat-title').click();s.$(`.popover:not([hidden]) [data-stream-id="fixture:${id}"]`).click();};
  show('b');scale=2;show('a');assert.equal(thread.scrollTop,500);
});

test('copy does not start a card drag and feedback resets when its card switches', async t => {
  const s=openShell(t);let captured=0;s.window.cc.writeClipboard=async()=>{};
  s.window.HTMLElement.prototype.setPointerCapture=function(){captured++;};
  await flush();s.choose('a');const copy=s.$('[data-pane=chat] .next-chat-copy');
  const down=new s.window.Event('pointerdown',{bubbles:true});Object.assign(down,{button:0,pointerType:'mouse',pointerId:1,clientX:100,clientY:100});copy.dispatchEvent(down);
  assert.equal(captured,0);copy.click();await flush();assert.equal(copy.getAttribute('aria-label'),'Copied');
  s.$('[data-pane=chat] .next-chat-title').click();s.$('.popover:not([hidden]) [data-stream-id="fixture:b"]').click();
  assert.equal(copy.getAttribute('aria-label'),'Copy agent ID');
});

test('a press on the machine mark starts the same header grab', async t => {
  const s=openShell(t,1440,null,false,window=>{window.__PENTACLE_CONFIG__={hostIds:['local','other']};});let captured=0;
  s.window.HTMLElement.prototype.setPointerCapture=function(){captured++;};await flush();s.choose('a');
  const mark=s.$('[data-pane=chat] .next-chat-machine');assert.equal(mark.hidden,false);
  const down=new s.window.Event('pointerdown',{bubbles:true});Object.assign(down,{button:0,pointerType:'mouse',pointerId:2,clientX:200,clientY:100});mark.dispatchEvent(down);
  assert.equal(captured,1);
});

test('each conversation has its own hidden scroll-to-bottom control when it does not overflow', async t => {
  const s=openShell(t); await flush(); s.choose('a');
  const assistant=s.$('[data-pane=assistant] .next-scroll-bottom');
  const chat=s.$('[data-pane=chat] .next-scroll-bottom');
  assert.ok(assistant && chat && assistant!==chat);
  for (const button of [assistant,chat]) { assert.equal(button.getAttribute('aria-label'),'Scroll to bottom'); assert.equal(button.title,'Scroll to bottom'); assert.equal(button.hidden,true); }
});

test('the scroll-to-bottom control affects only its own conversation', async t => {
  const s=openShell(t); await flush(); s.choose('a'); s.choose('b'); await flush();
  const first=s.$('[data-pane=chat] .thread'), second=s.$('[data-pane=chat2] .thread');
  for (const thread of [first,second]) {
    Object.defineProperty(thread,'clientHeight',{configurable:true,value:400});
    Object.defineProperty(thread,'scrollHeight',{configurable:true,value:1400});
    thread.scrollTop=1000; thread.dispatchEvent(new s.window.Event('scroll'));
  }
  first.scrollTop=600; first.dispatchEvent(new s.window.Event('scroll'));
  const own=s.$('[data-pane=chat] .next-scroll-bottom'), other=s.$('[data-pane=chat2] .next-scroll-bottom');
  assert.equal(own.hidden,false); assert.equal(other.hidden,true);
  own.click(); assert.equal(first.scrollTop,1400); assert.equal(second.scrollTop,1000); assert.equal(own.hidden,true);
});

test('a live paint respects an upward viewport move before its scroll event', async t => {
  const s=openShell(t); await flush(); s.choose('a'); await flush();
  const thread=s.$('[data-pane=chat] .thread'); let top=0;
  Object.defineProperty(thread,'clientHeight',{configurable:true,value:400});
  Object.defineProperty(thread,'scrollHeight',{configurable:true,value:2000});
  Object.defineProperty(thread,'scrollTop',{configurable:true,get:()=>top,set:value=>{top=Math.min(1600,Math.max(0,value));}});
  thread.getBoundingClientRect=()=>({width:700,height:400,top:0,bottom:400});
  s.sendState('queued',false); assert.equal(top,1600);
  thread.scrollTop=1200; // Native offset moved, but its scroll event has not fired yet.
  s.sendState('sending',false);
  assert.equal(top,1200,'live paint does not force the stale pinned position');
});

const chatCoreBundle = require('esbuild').buildSync({
  entryPoints: [require.resolve('../renderer/src/chat_core_entry.ts')],
  bundle: true, format: 'iife', platform: 'browser', write: false,
}).outputFiles[0].text;

async function openCustomLater(t, sendBridge, protectedHome = false) {
  const attempts = [];
  const streamId = 'fixture:front-desk';
  const question = {
    question_id: 'later-question', title: 'Which option?', body: 'Review the fixture.',
    producer_stream_id: 'fixture:asker', spec_id: null, state: 'open', snoozed_until: null,
    response_mode: 'single_choice', options: [{ label: 'Approve', value: 'yes' }],
    ...(protectedHome ? { assistant_home: true } : {}),
  };
  const snooze = t.mock.fn(async () => ({ ok: true }));
  let frames;
  const s = openShell(t, 1440, null, false, window => {
    window.structuredClone = structuredClone;
    window.eval(chatCoreBundle);
    t.after(() => window.PentacleChatStore.dispose());
  }, {
    async chatSendCorrelated(host, session, text, requestId, optimisticId) {
      const args = { streamId: host + ':' + session, text, requestId, optimisticId };
      attempts.push(args);
      return sendBridge?.(args, attempts.length) ?? { ok: true };
    },
    async chatSendReceipt() { return { ok: true, state: 'unknown' }; },
    onChatStreamFrame(listener) { frames = listener; },
    getChatStreamState: async () => ({
      connected: true,
      sessions: [{ stream_id: streamId, host: 'fixture', provider: 'composite', session_kind: 'assistant_composite',
        ...(protectedHome ? { capabilities: { thread_home_v2: true, protected_home_v1: true } } : {}) }],
      events: [],
      notifications: [{
        notification_id: 'later-notice', producer: 'agent_question.v1', title: question.title,
        state: 'open', answer_to_stream_id: question.producer_stream_id, question,
      }],
    }),
    promptList: async () => ({ ok: true, questions: [question] }),
    promptSnooze: snooze,
  });
  const controller = s.window.PentacleChatStore;
  await flush();
  s.$('button[aria-label="Questions (1)"]').click();
  const action = label => [...s.window.document.querySelectorAll('.questions-face button')]
    .find(button => button.textContent === label);
  action('Later').click();
  if (protectedHome) return { s, action, attempts, snooze };
  action('Something else').click();
  const input = s.$('.questions-face .next-question-later textarea');
  input.value = 'After the review';
  input.dispatchEvent(new s.window.Event('input', { bubbles: true }));
  action('Send to front desk').click();
  await flush();
  assert.equal(attempts.length, 1);
  assert.equal(attempts[0].streamId, streamId);
  assert.equal(attempts[0].text, 'Later for question later-question "Which option?": After the review');
  assert.equal(snooze.mock.callCount(), 0);
  assert.ok(s.$('button[aria-label="Questions (1)"]'));
  let sequence = 42;
  function echo(attempt, optimisticId = attempt.optimisticId) {
    frames({ type: 'chat.event', event: {
      stream_id: streamId, provider: 'composite', kind: 'USER', text: attempt.text,
      optimistic_id: optimisticId, message_id: optimisticId, daemon_seq: sequence++,
      timestamp: new Date().toISOString(),
      raw: { assistant_composite: true, input_identity: optimisticId, input_request_id: attempt.requestId },
    } });
  }
  function assertSent() {
    const id = attempts[0].optimisticId;
    const state = controller.getState();
    assert.equal(state.optimisticSends[id], undefined);
    const delivered = state.events.filter(event => event.optimistic_id === id);
    assert.equal(delivered.length, 1, 'the rendered thread has one logical send');
    assert.equal(delivered[0].client_origin, true);
    assert.equal(delivered[0].receiptDirectMatch, true);
    assert.ok(Number.isFinite(delivered[0].correlatedDaemonSeq));
    assert.equal(s.$('.questions-face .next-question-later [role="status"]')?.textContent, 'Message sent');
    assert.equal(s.$('.questions-face .next-question-later [role="alert"]'), null);
    assert.equal(action('Sending…'), undefined);
  }
  return { action, attempts, echo, frames, assertSent, $: s.$ };
}

test('Later opens the existing assistant composer for a verified home question', async t => {
  const { s, action, attempts, snooze } = await openCustomLater(t, null, true);
  const pane = '[data-pane=assistant]';
  const input = draft(s, pane, 'Existing draft');
  assert.ok(action('1 hour'));
  action('Open Assistant').click();
  assert.equal(s.$(pane + ' [data-next-message]'), input);
  assert.equal(s.$(pane).hidden, false);
  assert.equal(input.value, 'Existing draft\n\nDiscuss when to revisit question later-question.');
  assert.equal(attempts.length, 0);
  assert.equal(snooze.mock.callCount(), 0);
});

test('custom Later confirms a correlated assistant USER event after the send row is pruned', async t => {
  const later = await openCustomLater(t);
  const [attempt] = later.attempts;
  assert.equal(later.action('Sending…')?.disabled, true, 'a local optimistic event is pending');
  later.echo(attempt);
  later.frames({ type: 'send.result', request_id: attempt.requestId, state: 'landed', delivery: 'landed' });
  later.assertSent();
});

test('custom Later clears a definitive error after retrying the same optimistic ID', async t => {
  const later = await openCustomLater(t, async (_, count) =>
    count === 1 ? { ok: false, error: 'Fixture send refused' } : { ok: true });
  assert.equal(later.$('.questions-face .next-question-later [role="alert"]')?.textContent, 'Fixture send refused');
  later.action('Retry').click();
  await flush();
  const [original, retry] = later.attempts;
  assert.equal(later.attempts.length, 2);
  assert.equal(retry.optimisticId, original.optimisticId);
  assert.notEqual(retry.requestId, original.requestId);
  later.frames({ type: 'send.result', request_id: original.requestId, delivery: 'not_landed' });
  assert.equal(later.action('Sending…')?.disabled, true, 'the failed attempt cannot affect the retry');
  later.echo(retry);
  later.assertSent();
});

test('custom Later reconciles a timeout using the original request and confirms delivery', async t => {
  const later = await openCustomLater(t, async (_, count) => {
    if (count === 1) throw new Error('Fixture dispatch timed out');
    return { ok: true };
  });
  const [original] = later.attempts;
  const retryButton = later.action('Retry');
  assert.equal(retryButton?.disabled, false);
  retryButton.click();
  await flush();
  assert.equal(later.attempts.length, 2);
  const retry = later.attempts[1];
  assert.equal(retry.optimisticId, original.optimisticId);
  assert.equal(retry.requestId, original.requestId);
  later.echo(retry);
  later.assertSent();
});

test('custom Later keeps the matching landed frame over a different USER and late transport error', async t => {
  let finishDispatch;
  const later = await openCustomLater(t, () => new Promise(resolve => { finishDispatch = resolve; }));
  const [attempt] = later.attempts;
  later.echo(attempt, 'another-optimistic-id');
  assert.equal(later.action('Sending…')?.disabled, true, 'matching text on another ID is insufficient');
  later.echo(attempt);
  const beforeReply = later.$('.questions-face .next-question-later [role="status"]')?.textContent;
  finishDispatch({ ok: false, error: 'Reply lost after commit' });
  await flush();
  later.assertSent();
  assert.equal(beforeReply, 'Message sent', 'confirmation does not wait for the transport reply');
  assert.equal(later.attempts.length, 1);
});

// ---- Questions is a face of the Lanes seat (spec_pentacle__web_question_card_types_2026_12, item 1)
async function openSeatShell(t, questionCount = 2, width = 1440) {
  const streamId = 'fixture:front-desk';
  const notifications = Array.from({ length: questionCount }, (_, index) => ({
    notification_id: `seat-notice-${index}`, producer: 'agent_question.v1', title: `Seat question ${index + 1}`,
    state: 'open', answer_to_stream_id: 'fixture:asker',
    question: {
      question_id: `seat-question-${index}`, title: `Seat question ${index + 1}`, body: 'Pick one.', producer_stream_id: 'fixture:asker',
      spec_id: null, state: 'open', snoozed_until: null, response_mode: 'single_choice', options: [{ label: 'Approve', value: 'yes' }],
    },
  }));
  const transport = { version: 1, onNavigate: cb => { transport.navigate = cb; }, onShowing: () => {}, ready: () => {}, setAttention: () => {} };
  const s = openShell(t, width, null, false, window => {
    window.structuredClone = structuredClone;
    window.eval(chatCoreBundle);
    window.pentacleShell = transport;
    t.after(() => window.PentacleChatStore.dispose());
  }, {
    onChatStreamFrame() {},
    getChatStreamState: async () => ({
      connected: true,
      sessions: [{ stream_id: streamId, host: 'fixture', provider: 'composite', session_kind: 'assistant_composite' }],
      events: [], notifications,
    }),
    promptList: async () => ({ ok: true, questions: notifications.map(item => item.question) }),
    promptSnooze: async () => ({ ok: true }),
  });
  await flush(); await flush();
  const shown = selector => { const node = s.$(selector); return !!node && !node.hidden && !node.closest('[hidden]'); };
  const all = selector => [...s.window.document.querySelectorAll(selector)];
  return { s, transport, shown, all, label: name => s.$(`button[aria-label^="${name}"]`) };
}

test('the question mark and the Atlas button open, swap and close one seat; no question popover exists', async t => {
  const { s, shown, label, all } = await openSeatShell(t);
  assert.equal(s.$('.questions-popover'), null);
  if (shown('.lanes-card')) label('Atlas').click();
  assert.equal(shown('.lanes-card'), false);
  label('Questions').click();
  assert.equal(shown('.lanes-card'), true);
  assert.equal(shown('.questions-face'), true);
  assert.equal(shown('.lanes-face'), false);
  assert.equal(label('Questions').classList.contains('on'), true);
  assert.equal(s.$('.popover')?.hidden !== false, true, 'no popover opens');
  label('Atlas').click();
  assert.equal(shown('.lanes-card'), true);
  assert.equal(shown('.lanes-face'), true);
  assert.equal(shown('.questions-face'), false);
  assert.equal(label('Atlas').classList.contains('on'), true);
  assert.equal(label('Questions').classList.contains('on'), false);
  label('Atlas').click();
  assert.equal(shown('.lanes-card'), false, 'pressing the showing face closes the seat');
  label('Questions').click();
  assert.equal(shown('.questions-face'), true);
  label('Questions').click();
  assert.equal(shown('.lanes-card'), false);
  assert.equal(all('.lanes-card').length, 1, 'one seat, not two');
});

for (const [how, label] of [['Questions takes the seat', 'Questions'], ['the seat is closed', 'Atlas']]) {
  test(`speaking into a lane's card ends within two seconds when ${how}`, async t => {
    const { card } = require('../services/chat-stream-v2/tests/fixtures/typed_cards_v1.json').cards.find(one => one.id === 'review');
    const microphone = fakeMicrophone();
    const lane = { lane_id: 'lane-a', title: 'Lane', state: 'active', activity: 'working', members_total: 1,
      detail_revision: 'a'.repeat(64), version: 1, members: [{ spec_id: 'spec-a', title: 'Spec A', status: 'ready_for_dev' }] };
    const detail = { goals: [], goals_total: 0, members: lane.members, members_total: 1, members_next: null };
    const s = openShell(t, 1440, null, false, window => {
      const { env } = microphone;
      Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
      Object.defineProperty(window.navigator, 'mediaDevices', { configurable: true, value: env.navigator.mediaDevices });
      Object.assign(window, { AudioContext: env.AudioContext, MediaRecorder: env.MediaRecorder,
        matchMedia: query => ({ matches: query.includes('reduced-motion'), addEventListener() {}, removeEventListener() {} }) });
      window.cc.workLanesShow = async () => ({ type: 'work_lanes.show.ok', lane: { lane_id: 'lane-a', version: 1 }, detail_revision: lane.detail_revision,
        ...detail, projection: { lane_id: 'lane-a', ...detail } });
    });
    await flush();
    s.frame({ connected: true, state_version: 1, work_lanes: { lanes: [lane] } });
    await flush();
    s.frame({ type: 'notification', notification: { notification_id: 'lane-notice', producer: 'agent_question.v1', title: 'Lane review', state: 'open',
      answer_to_stream_id: 'fixture:a',
      question: { producer_stream_id: 'fixture:a', question_id: 'lane-question', title: 'Lane review', body: 'Look.', spec_id: 'spec-a', state: 'open', snoozed_until: null,
        response_mode: 'single_choice', options: [{ label: 'Approve', value: 'yes' }], card } } });
    await flush();
    // With a second question waiting the Questions face opens on its list, not on this question's card.
    s.frame({ type: 'notification', notification: linkedQuestion('fixture:a', 'other-question') });
    await flush();
    const button = name => s.$(`button[aria-label^="${name}"]`);
    if (s.$('.lanes-card').hidden) button('Atlas').click();
    s.$('.lanes-face [data-lanes-action="open-lane"]').click(); await flush(); await flush();
    s.$('.lanes-face .nq-footer-main .nq-secondary').click();
    const clock = handClock(t, s.$('.lanes-face').ownerDocument.defaultView);
    s.$('.lanes-face .nq-mic').click(); await flush();
    assert.deepEqual(microphone.opened.map(track => track.open), [true]);
    button(label).click(); await flush();
    clock.pass(1900); await flush();
    assert.deepEqual(microphone.opened.map(track => track.open), [false]);
  });
}

test('each face keeps its place while the other shows or the seat is closed', async t => {
  const { s, shown, label, all } = await openSeatShell(t);
  label('Questions').click();
  all('.nq-row')[1].click();
  assert.equal(s.$('.nq-title').textContent, 'Seat question 2');
  label('Atlas').click();
  label('Questions').click();
  assert.equal(s.$('.nq-title').textContent, 'Seat question 2');
  label('Questions').click();
  assert.equal(shown('.lanes-card'), false);
  label('Questions').click();
  assert.equal(s.$('.nq-title').textContent, 'Seat question 2');
  assert.equal(label('Questions').dataset.count, '2', 'the rail count is unchanged');
});

test('a shell navigation to questions opens the seat on Questions, to lanes swaps, and repeating either leaves it open', async t => {
  const { s, transport, shown } = await openSeatShell(t);
  transport.navigate('questions');
  assert.equal(shown('.questions-face'), true);
  transport.navigate('questions');
  assert.equal(shown('.questions-face'), true);
  assert.equal(shown('.lanes-card'), true);
  transport.navigate('lanes');
  assert.equal(shown('.lanes-face'), true);
  assert.equal(shown('.questions-face'), false);
  transport.navigate('lanes');
  assert.equal(shown('.lanes-face'), true);
  transport.navigate('questions');
  assert.equal(shown('.questions-face'), true);
  assert.equal(s.$('.questions-popover'), null);
});

test('under 600 px the Questions face takes the stage like Lanes and the seat shows Lanes after a reload', async t => {
  const phone = await openSeatShell(t, 2, 480);
  phone.label('Questions').click();
  assert.equal(phone.shown('.questions-face'), true);
  const reloaded = await openSeatShell(t);
  assert.equal(reloaded.s.$('.lanes-face').hidden, false);
  assert.equal(reloaded.s.$('.questions-face').hidden, true);
});

test('the assistant keeps the direct composer and draft across the Threads switch', async t => {
  const s = openShell(t);
  await flush();
  const pane = '[data-pane=assistant]';
  const input = draft(s, pane, 'What is next?');
  s.rows[0].capabilities = { thread_home_v2: true };
  s.inventory();
  await flush();
  assert.equal(s.$(pane + ' [data-next-message]'), input);
  s.$(pane + ' [data-next-send]').click();
  await flush();
  assert.deepEqual(s.calls.filter(call => call[0] === 'send').map(call => call.slice(1, 3)),
    [['fixture:assistant', 'What is next?']]);
});

async function openEarlierHome(t, ledgerOnly = false, historyPage) {
  const stream = 'fixture:assistant', source = 'thr-earlier', message = 'earlier-message';
  const kind = ledgerOnly ? 'thread_event' : 'operator_message';
  const row = { subject_kind: kind, subject_stream: ledgerOnly ? '' : stream, subject_id: message,
    entry_kind: kind, happened_at: '2026-12-21T08:00:00Z', author: 'operator',
    opening_words: 'Earlier ledger message', detail: '', source_missing: false, pointer: {},
    full_text: true, text: 'Earlier ledger message' };
  const anchor = [row.happened_at, message, row.subject_kind, row.subject_stream];
  const calls = [];
  const resolutions = [];
  const visible = [];
  let browserScope = { namespace: 'a'.repeat(64), connectionGeneration: 1 };
  let finishResolution;
  const resolution = new Promise(resolve => { finishResolution = resolve; });
  const shell = openShell(t, 1440, null, false, window => {
    const link = ledgerOnly ? `ledgerAnchor=${encodeURIComponent(JSON.stringify(anchor))}` : `message=${message}`;
    window.history.replaceState(null, '', `/next/?thread=${source}&${link}`);
    window.PentacleChatStore.getState().sessions[0].capabilities = { protected_home_v1: true, shared_home_history_v1: true };
    const detail = window.PentacleChatStore.selectSessionDetail;
    window.PentacleChatStore.selectSessionDetail = id => id === stream ? { transcriptItems: visible } : detail(id);
    const render = window.PentacleChatView.renderTranscriptTimelineHtml;
    window.PentacleChatView.renderTranscriptTimelineHtml = (model, ...args) => model?.transcriptItems
      ? model.transcriptItems.map(item => `<p>${item.text ?? ''}</p>`).join('') : render(model, ...args);
    window.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
    window.HTMLDialogElement.prototype.close = function () { this.open = false; this.dispatchEvent(new window.Event('close')); };
    Object.assign(window.cc, {
      async threadScopeGet() { return browserScope; },
      threadHomeResolve: (...args) => { resolutions.push(args); return resolution; },
      async threadHomeHistory(...args) {
        calls.push(args);
        const first = { type: 'thread_ledger.assistant.home.history.ok', stream_id: stream,
          source_thread_id: source, entries: [row], next_key: anchor, has_more: false };
        return historyPage ? historyPage(first, calls.length) : first;
      },
    });
  });
  for (let turn = 0; turn < 20 && resolutions.length === 0; turn++) await flush();
  await flush();
  const scroller = shell.$('[data-pane=assistant] .thread');
  const scroll = reader(shell, scroller);
  scroll(1600);
  scroll(240);
  finishResolution({ type: 'thread_ledger.assistant.home.resolve.ok', stream_id: stream,
    source_thread_id: source, ...(ledgerOnly ? {} : { message_id: message }), earlier_history: true, ledger_anchor: anchor });
  for (let turn = 0; turn < 20 && calls.length === 0; turn++) await flush();
  await flush();
  assert.ok(shell.$('.assistant-earlier-history')?.textContent.includes(row.text));
  return { shell, calls, anchor, row, visible, scroller, resolutions,
    changeScope: scope => { browserScope = scope; } };
}

test('the earlier ledger reader sends the resolved anchor instead of starting at the newest page', async t => {
  const { shell, calls, anchor, scroller } = await openEarlierHome(t);
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0][3], anchor);
  scroller.scrollTop = 0;
  shell.$('.assistant-earlier-history button').click();
  assert.equal(scroller.scrollTop, 240);
});

test('the open Home archive can retry a rejected continuation without losing the anchor', async t => {
  const { shell, calls, anchor, row } = await openEarlierHome(t, false, (first, attempt) => {
    if (attempt === 1) return { ...first, has_more: true };
    const entry = { ...first.entries[0], subject_id: 'another-message',
      happened_at: attempt === 2 ? '2026-12-21T08:01:00Z' : '2026-12-21T07:59:00Z',
      text: attempt === 2 ? 'Wrong side of cursor' : 'Older archive message' };
    return { ...first, entries: [entry],
      next_key: [entry.happened_at, entry.subject_id, entry.subject_kind, entry.subject_stream] };
  });
  const dialog = shell.$('.assistant-earlier-history');
  const control = pattern => [...dialog.querySelectorAll('button')].find(b =>
    !b.hidden && !b.disabled && pattern.test(b.textContent));
  control(/Load earlier messages/).click();
  await flush();
  assert.deepEqual(calls[1][2], anchor);
  assert.ok(dialog.open && dialog.isConnected);
  assert.doesNotMatch(dialog.textContent, /Wrong side of cursor/);
  const retry = control(/retry/i);
  assert.ok(retry, 'rejected archive page must offer a retry without closing');
  assert.ok(dialog.textContent.includes(row.text));
  retry.click();
  await flush();
  assert.equal(calls.length, 3);
  assert.deepEqual(calls[2], calls[1]);
  assert.equal(shell.$('.assistant-earlier-history'), dialog);
  assert.ok(dialog.textContent.includes(row.text));
  assert.match(dialog.textContent, /Older archive message/);
  assert.equal(control(/retry|Load earlier messages/i), undefined);
});

test('the earlier ledger reader removes live overlap and clears on daemon disconnect', async t => {
  const { shell, calls, row, visible } = await openEarlierHome(t);
  visible.push({ id: row.subject_id, messageId: row.subject_id });
  shell.update();
  assert.ok(!shell.$('.assistant-earlier-history').textContent.includes(row.text));
  shell.frame({ connected: false, state_version: 2 });
  assert.equal(shell.$('.assistant-earlier-history'), null);
  assert.equal(calls.length, 1);
});

test('an earlier ledger link can seek a row without an assistant stream occurrence', async t => {
  const { resolutions, calls, anchor } = await openEarlierHome(t, true);
  assert.deepEqual(resolutions[0].slice(2), [null, anchor]);
  assert.deepEqual(calls[0][3], anchor);
});

test('rolling back the earlier ledger view clears the page without changing the direct draft', async t => {
  const { shell, calls } = await openEarlierHome(t);
  const composer = draft(shell, '[data-pane=assistant]', 'Keep my direct draft.');
  shell.rows[0].capabilities = { protected_home_v1: true };
  shell.inventory();
  assert.equal(shell.$('.assistant-earlier-history'), null);
  assert.equal(shell.$('[data-pane=assistant] [data-next-message]'), composer);
  assert.equal(composer.value, 'Keep my direct draft.');
  assert.equal(calls.length, 1);
});

test('an earlier ledger page clears when the browser scope is lost or rotated on the same connection', async t => {
  for (const change of ['loss', 'rotation']) {
    const { shell, calls, changeScope } = await openEarlierHome(t);
    changeScope(change === 'loss' ? null : { namespace: 'b'.repeat(64), connectionGeneration: 1 });
    if (change === 'loss') shell.update();
    else shell.frame({ type: 'pong' });
    await flush();
    assert.equal(shell.$('.assistant-earlier-history'), null, change);
    assert.equal(calls.length, 1);
  }
});

test('Threads opens a chat pane, sends in its own scope and survives other menus and full screen', async t => {
  const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
  const { fakeIndexedDB } = require('./helpers/thread_indexed_db');
  const sent = [];
  let disconnect;
  const s = openShell(t, 1080, null, false, window => {
    window.indexedDB = fakeIndexedDB();
    Object.assign(window.cc, {
      onDisconnect(fn) { disconnect = fn; },
      async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
      async threadList() { return { ...wire.list, start_protocol: 'composite_v2' }; },
      async threadShow() { return wire.show; },
      async threadTimeline() { return wire.timeline; },
      async threadAppend(scope, frame) { sent.push(frame); return { ...wire.append, request_id: frame.request_id }; },
    });
  });
  const until = async read => {
    for (let i = 0; i < 80 && !read(); i++) await flush();
    assert.ok(read(), String(read));
  };
  const rail = s.$('[aria-label=Threads]');
  rail.click();
  await until(() => s.$('.popover .threads-row'));
  s.$('.popover .threads-row').click();
  await until(() => s.$('.stage .threads-detail [data-next-message]'));
  assert.ok(rail.querySelector('svg circle'));
  assert.equal(s.$('.popover').hidden, true);
  const pane = s.$('.stage .threads-detail').closest('.chat-card');
  assert.ok(pane.querySelector('.card-head'));
  assert.ok(pane.querySelector('.thread .thread-inner'));
  assert.equal(pane.querySelector('.terminal,.status,[aria-label=Delete],[aria-label=Rename]'), null);
  const title = pane.querySelector('.next-chat-title');
  title.getBoundingClientRect = () => ({left: 453});
  title.closest('.card-title').getBoundingClientRect = () => ({bottom: 72});
  title.click();
  await until(() => s.$('.popover.chat-switch .next-chat-pick'));
  const menu = s.$('.popover');
  assert.equal(menu.style.getPropertyValue('--switch-x'), '445px');
  assert.equal(menu.style.getPropertyValue('--switch-y'), '78px');
  assert.equal(menu.querySelector('.threads-tabs, .threads-group, .next-chat-delete'), null);
  assert.equal(menu.querySelector('[aria-current=true]').textContent, 'Existing');
  assert.equal(title.getAttribute('aria-expanded'), 'true');
  await until(() => menu.querySelector('.next-chat-new:not([hidden])'));
  menu.querySelector('.next-chat-new').click();
  assert.ok(menu.querySelector('[aria-label="First message"]'));
  title.dispatchEvent(new s.window.KeyboardEvent('keydown', { key:'Escape', bubbles:true }));
  assert.equal(menu.hidden, true);
  assert.equal(title.getAttribute('aria-expanded'), 'false');
  assert.equal(s.window.document.activeElement, title);
  assert.equal(pane.querySelector('.threads-mark svg path')?.getAttribute('d'), require('../pentacle-chat-core/src/services/threadMarks.ts').threadMarks(threadWire.list.threads.map(row => row.thread_id)).get(threadWire.show.thread_id));
  const input = draft(s, '.threads-detail', 'first\nsecond');
  input.dispatchEvent(new s.window.KeyboardEvent('keydown', { key:'Enter', shiftKey:true, bubbles:true }));
  assert.equal(sent.length, 0);
  s.$('[aria-label=Settings]').click();
  s.$('.stage').click();
  assert.equal(s.$('.pane').hidden, true, 'selecting a row opens the full pane');
  pane.querySelector('[aria-label="Leave full screen"]').click();
  pane.querySelector('[aria-label="Full screen"]').click();
  assert.equal(s.$('.pane').hidden, true);
  pane.querySelector('[aria-label="Leave full screen"]').click();
  assert.equal(s.$('.threads-detail [data-next-message]'), input);
  input.dispatchEvent(new s.window.KeyboardEvent('keydown', { key:'Enter', bubbles:true }));
  await until(() => sent.length === 1);
  assert.equal(sent[0].input, 'first\nsecond');
  assert.equal(sent[0].thread_id, wire.show.thread_id);
  assert.equal(s.calls.some(([name]) => name === 'send'), false);
  s.choose('a');
  assert.equal(s.shown().length, 2);
  assert.ok(s.shown().includes(pane));
  disconnect({ epoch: 1 });
  assert.equal(s.$('.threads-detail'), null);
  assert.equal(s.shown().length, 1);
});

const threadWire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const binding = { stream_id: 'fixture:a', generation: 'generation-a' };
async function eventually(read) {
  for (let i = 0; i < 80 && !read(); i++) await flush();
  assert.ok(read(), String(read));
  return read();
}
function boundShell(t, { chat = binding, lose = false } = {}) {
  const starts = [], appends = [];
  let disconnect;
  const shell = openShell(t, 1080, null, false, window => {
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    Object.assign(window.cc, {
      onDisconnect(fn) { disconnect = fn; },
      async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
      async threadList() { return { ...threadWire.list, start_protocol: 'composite_v2', chat_spawn: true }; },
      async threadShow() { return { ...threadWire.show, chat, lead: chat, append_protocol:'composite_v2', append_target: null }; },
      async threadTimeline() { return threadWire.timeline; },
      async threadAppend(scope, payload) { appends.push(payload); },
      async chatSpawnCatalog() { return { ok:true, catalog: { catalog_version:'v1',
        profiles: { desktop_manual: { codex: ['model','high'] } }, models: { codex: { model: { efforts:['high'] } } } } }; },
      async threadSpawn(scope, frame) {
        starts.push(frame);
        if (lose && starts.length === 1) throw new Error('Connection lost');
        return { type:'thread_ledger.thread.spawn.ok', request_id:frame.request_id, thread_id:threadWire.show.thread_id, chat:binding };
      },
    });
  });
  shell.rows[1].session_generation = binding.generation;
  shell.rows[2].session_generation = 'generation-b';
  async function start() {
    shell.$('[aria-label=Threads]').click();
    (await eventually(() => shell.$('.popover .next-chat-new:not([hidden])'))).click();
    (await eventually(() => shell.$('.setup [data-set=provider]'))).click();
    shell.$('.setup [data-set=model]').click();
    const button = shell.$('.setup .start');
    assert.equal(button.textContent, 'Start thread');
    button.click(); button.click();
  }
  return { ...shell, starts, appends, start, disconnect: () => disconnect({epoch:1}) };
}

test('New thread uses Chat picker, retries the same empty start and opens the actual Chat card', async t => {
  const s = boundShell(t, {lose:true});
  await s.start();
  await eventually(() => s.$('.setup [role=alert]'));
  s.disconnect();
  await s.start();
  const card = await eventually(() => s.$('.chat-card:not([hidden]) [data-next-message]')?.closest('.chat-card'));
  assert.equal(s.starts.length, 2);
  assert.ok(s.starts[0].request_id);
  assert.deepEqual(s.starts[1], s.starts[0]);
  assert.deepEqual(Object.keys(s.starts[0]).sort(), ['catalog_version','effort','host','model','provider','request_id','resolution_source','type']);
  assert.equal(s.starts[0].type, 'thread_ledger.thread.spawn');
  assert.ok(!card.classList.contains('thread-card'));
  assert.match(card.querySelector('.thread-inner').textContent, /Transcript for fixture:a/);
  assert.ok(s.focused.at(-1).includes('fixture:a'));
  assert.equal(card.querySelector('.next-chat-machine svg path')?.getAttribute('d'), require('../pentacle-chat-core/src/services/threadMarks.ts').threadMarks(threadWire.list.threads.map(row => row.thread_id)).get(threadWire.show.thread_id));
  card.querySelector('.next-chat-title').click();
  await eventually(() => s.$('.popover.chat-switch .next-chat-new'));
  s.$('.stage').click();
  const box = draft(s, '.chat-card:not([hidden])', 'ordinary chat');
  box.dispatchEvent(new s.window.KeyboardEvent('keydown', { key:'Enter', bubbles:true }));
  await eventually(() => s.calls.some(([name]) => name === 'send'));
  assert.equal(s.calls.filter(([name]) => name === 'send').length, 1);
  assert.equal(s.appends.length, 0);
  s.rows[1].session_generation = 'another';
  s.update();
  await eventually(() => s.$('.thread-card:not([hidden]) .threads-history'));
  assert.equal(s.$('.chat-card:not([hidden]) [data-next-message]'), null);
  assert.equal(s.focused.at(-1).includes('fixture:a'), false);
});

test('a contradictory spawn receipt never grants either composer, even with another live agent', async t => {
  const s = boundShell(t, {chat:{stream_id:'fixture:b',generation:'generation-b'}});
  await s.start();
  await eventually(() => s.$('.thread-card:not([hidden]) .threads-history .thread-inner')?.textContent);
  assert.equal(s.$('.chat-card:not([hidden]) [data-next-message]'), null);
  assert.equal(s.focused.some(ids => ids.includes('fixture:b')), false);
});

test('a listed binding opens Chat once, keeps its draft and restores saved history when the agent leaves', async t => {
  const s = boundShell(t);
  await flush();
  s.choose('a');
  draft(s, '.chat-card:not([hidden])', 'draft for the agent');
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  await eventually(() => s.$('.chat-card:not([hidden]) .next-chat-machine[aria-label=Thread]'));
  assert.equal(s.shown().length, 1);
  assert.equal(s.shown()[0].querySelector('[data-next-message]').value, 'draft for the agent');
  s.rows.splice(1, 1);
  s.inventory();
  await eventually(() => s.$('.thread-card:not([hidden]) .threads-history .thread-inner')?.textContent);
  assert.equal(s.shown().length, 1);
  assert.equal(s.shown()[0].querySelector('[data-next-message]'), null);
  // A closed agent disappears from show.chat even on another device's
  // thread. A fresh socket may still advertise the scoped append protocol.
  s.disconnect();
  s.window.cc.threadShow = async () => ({ ...threadWire.show, lead:null, lead_qualifies:false,
    append_target:null, append_protocol:'composite_v2' });
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  await eventually(() => s.$('.thread-card:not([hidden]) .threads-history .thread-inner')?.textContent);
  await eventually(() => s.shown()[0].querySelector('.composer-host[hidden], [data-next-message]'));
  const input = s.shown()[0].querySelector('[data-next-message]');
  if (input) {
    draft(s, '.chat-card:not([hidden])', 'do not redirect');
    input.dispatchEvent(new s.window.KeyboardEvent('keydown', { key:'Enter', bubbles:true }));
    for (let i = 0; i < 80; i++) await flush();
  }
  assert.equal(s.appends.length, 0);
  assert.equal(input, null);
});

test('a plain finished thread link reads the original outside browse, without opening a home alias', async t => {
  const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
  const calls = [], id = wire.show.thread_id;
  const s = openShell(t, 1440, null, false, window => {
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    window.history.replaceState(null, '', '/next/?thread=' + id);
    window.PentacleChatStore.getState().sessions[0].capabilities = { protected_home_v1: true };
    Object.assign(window.cc, {
      async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
      async threadHomeResolve() { throw new Error('thread_not_found'); },
      async threadList(scope, view) { calls.push(view); return { ...wire.list, view, threads: [] }; },
      async threadShow(scope, key) { calls.push(['show', key]); return { ...wire.show, state: 'finished' }; },
      async threadTimeline(scope, key) { calls.push(['timeline', key]); return wire.timeline; },
    });
  });
  for (let i = 0; i < 80 && calls.length < 3; i++) await flush();
  assert.deepEqual(calls, ['open_attention', ['show', id], ['timeline', id]]);
  assert.ok(s.$('.stage .threads-detail'));
  assert.equal(s.$('.stage .threads-detail .next-chat-title').textContent, wire.show.title);
});

function useRealChatView(window) {
  const { outputFiles: [view] } = require('esbuild').buildSync({
    entryPoints: [require.resolve('../renderer/src/shared_transcript_view.ts')],
    bundle: true, format: 'iife', globalName: 'fixtureChatView', platform: 'browser', write: false,
  });
  window.eval(view.text);
  Object.assign(window.PentacleChatView, window.fixtureChatView);
}

for (const entry of ['ordinary Chat', 'finished thread link']) {
  test(entry + ' shares copy and message presentation without opening a lead stream', async t => {
    const wire = threadWire, copies = [], calls = [], linked = entry !== 'ordinary Chat';
    const [answerWire, questionWire] = wire.timeline.entries;
    const answer = 'Read [this receipt](https://fixture.invalid/receipt).';
    const question = 'Is the receipt ready?';
    const entries = [
      { ...answerWire, opening_words: answer, text: answer, full_text: true },
      { ...questionWire, opening_words: question, text: question, full_text: true },
      { subject_kind: 'thread_event', entry_kind: 'thread_event', subject_stream: '', subject_id: '64',
        happened_at: '2026-12-20T02:00:01Z', author: 'fixture:desk', detail: 'lead_set',
        opening_words: 'fixture:a @ generation-a', source_missing: false, pointer: { sequence: 64 } },
      { subject_kind: 'thread_event', entry_kind: 'thread_event', subject_stream: '', subject_id: '63',
        happened_at: '2026-12-20T02:00:00Z', author: 'fixture:desk', detail: 'opened',
        opening_words: wire.show.title, source_missing: false, pointer: { sequence: 63 } },
    ];
    const s = openShell(t, 1440, null, false, window => {
      useRealChatView(window);
      Object.defineProperty(window.navigator, 'clipboard', { value: { async writeText(text) { copies.push(text); } } });
      window.PentacleChatStore.selectSessionDetail = id => ({ streamId: id, transcriptItems: [
        { id: 'question', kind: 'USER', isUser: true, tone: 'user', displayRule: 'bubble:user', text: question },
        { id: 'answer', kind: 'ASSIST_TEXT', tone: 'assistant', displayRule: 'bubble:assistant', text: answer },
      ] });
      if (linked) {
        window.history.replaceState(null, '', '/next/?thread=' + wire.show.thread_id);
        window.PentacleChatStore.getState().sessions[0].capabilities = { protected_home_v1: true };
      }
      window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
      Object.assign(window.cc, {
        async threadHomeResolve() { throw new Error('thread_not_found'); },
        async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
        async threadList() { return { ...wire.list, threads: [] }; },
        async threadShow(scope, threadId) {
          calls.push(['show', scope, threadId]);
          return { ...wire.show, state: 'finished', closed_protocol: 'composite_v2', revision: 'fixture-revision' };
        },
        async threadTimeline(scope, threadId) {
          calls.push(['timeline', scope, threadId]);
          const last = entries.at(-1);
          return { ...wire.timeline, entries, next_key: [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] };
        },
        async threadSpawn() { calls.push(['spawn']); },
        async threadAppend() { calls.push(['append']); },
      });
    });
    await flush();
    if (!linked) s.choose('a');
    const history = await eventually(() => {
      const host = s.shown()[0]?.querySelector('.thread-inner');
      return host?.querySelectorAll('.slot-chat-copy-btn').length === 2 && host;
    });
    assert.match(history.textContent, /Is the receipt ready\?/);
    assert.doesNotMatch(history.textContent, /Existing|generation-a/);
    assert.equal(history.querySelector('a').getAttribute('href'), 'https://fixture.invalid/receipt');
    history.querySelector('.slot-chat-copy-btn').click(); await flush();
    assert.deepEqual(copies, [question]);
    await eventually(() => s.shown()[0].querySelector('[data-next-message]'));
    if (linked) {
      assert.equal(s.shown()[0].querySelector('select'), null);
      assert.equal(s.focused.some(ids => ids.includes('fixture:a')), false);
      assert.deepEqual(calls, ['show', 'timeline'].map(type => [type, 'a'.repeat(64), wire.show.thread_id]));
    } else {
      assert.ok(s.focused.at(-1).includes('fixture:a'));
      assert.deepEqual(calls, []);
    }
  });
}

test('lead-only thread counts new messages while reading and uses Chat’s scroll-to-bottom control', async t => {
  const latest = n => ({ ...threadWire.timeline.entries[0], subject_id: 'answer-' + n,
    happened_at: new Date(Date.UTC(2026, 11, 21, 0, 0, n)).toISOString(), full_text: true, text: 'New answer ' + n });
  const initial = Array.from({ length: 20 }, (_, n) => latest(n)).reverse();
  const metadata = { subject_kind: 'thread_event', entry_kind: 'thread_event', subject_stream: '', subject_id: 'older-opening',
    happened_at: '2026-12-20T02:00:00Z', author: 'fixture:desk', detail: 'opened', opening_words: threadWire.show.title,
    source_missing: false, pointer: { sequence: 1 } };
  const notice = { ...metadata, subject_id: 'notice', detail: 'notice', opening_words: 'Scheduled notice',
    happened_at: '2026-12-21T00:00:23.000Z' };
  let entries = initial, nextPoll;
  const s = openShell(t, 1440, null, false, window => {
    useRealChatView(window);
    const set = window.setTimeout.bind(window);
    window.setTimeout = (fn, ms) => {
      if (ms === 5000) { nextPoll = fn; return 0; }
      return set(fn, ms);
    };
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    Object.assign(window.cc, {
      async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
      async threadList() { return threadWire.list; },
      async threadShow() { return threadWire.show; },
      async threadTimeline(_scope, _id, after) {
        const rows = !after ? entries : after[1] === metadata.subject_id ? [] : [metadata];
        const last = rows.at(-1);
        return { ...threadWire.timeline, entries: rows, has_more: !after,
          next_key: last ? [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] : null };
      },
    });
  });
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  const pane = await eventually(() => s.shown()[0]?.querySelector('.threads-history .slot-chat-copy-btn') && s.shown()[0]);
  const history = pane.querySelector('.threads-history');
  const jump = pane.querySelector('.next-scroll-bottom');
  const rowCount = () => history.querySelectorAll('[data-transcript-key]').length;
  Object.defineProperties(history, {
    clientHeight: { value: 100 },
    scrollHeight: { get: () => rowCount() * 30 },
  });
  const scrollTo = top => { history.scrollTop = top; history.dispatchEvent(new s.window.Event('scroll')); };
  scrollTo(500);
  assert.equal(jump.hidden, true);
  scrollTo(90);
  assert.equal(jump.hidden, false);
  assert.equal(jump.getAttribute('aria-label'), 'Scroll to bottom');
  pane.querySelector('.threads-older').click(); await flush();
  assert.equal(jump.getAttribute('aria-label'), 'Scroll to bottom');
  const afterOlder = history.scrollTop;
  entries = [notice, latest(22), latest(21), ...initial];
  await nextPoll();
  assert.equal(jump.getAttribute('aria-label'), 'Scroll to bottom, 2 unread');
  assert.equal(afterOlder, 90);
  assert.equal(history.scrollTop, 90);
  assert.match(jump.textContent, /2/);
  assert.match(history.textContent, /Scheduled notice/);
  await nextPoll();
  assert.equal(jump.getAttribute('aria-label'), 'Scroll to bottom, 2 unread');
  jump.click();
  assert.equal(jump.hidden, true);
  assert.equal(jump.getAttribute('aria-label'), 'Scroll to bottom');
  entries = [latest(24), ...entries];
  await nextPoll();
  assert.equal(history.scrollTop, history.scrollHeight - history.clientHeight);
  assert.equal(jump.hidden, true);
});

test('losing access to the selected conversation removes its open picture', async t => {
  let denied = false, poll;
  const s = openShell(t, 1440, null, false, window => {
    useRealChatView(window);
    window.HTMLImageElement.prototype.decode = async () => {};
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    const set = window.setTimeout.bind(window);
    window.setTimeout = (fn, ms) => {
      if (ms === 5000) { poll = fn; return 0; }
      return set(fn, ms);
    };
    Object.assign(window.cc, {
      async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
      async threadList() { return threadWire.list; },
      async threadShow() { return threadWire.show; },
      async chatFetchBlob() { return { ok: true, content_b64: 'YWJj' }; },
      async threadTimeline() {
        if (denied) throw Object.assign(new Error('Thread unavailable'), { code: 'thread_unavailable' });
        const image = { ...threadWire.timeline.entries[1], full_text: true, text: 'Caption',
          attachments: [{ key: 'a'.repeat(64), mime: 'image/png' }] };
        return { ...threadWire.timeline, entries: [image],
          next_key: [image.happened_at, image.subject_id, image.subject_kind, image.subject_stream] };
      },
    });
  });
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  (await eventually(() => s.$('.thread-card .slot-chat-media-button[data-viewer-src]'))).click();
  await eventually(() => s.$('.picture-card:not([hidden]) .picture-image[src]') && poll);
  denied = true;
  await poll();
  assert.equal(s.$('.thread-card [data-transcript-key]'), null);
  assert.equal(s.$('.picture-card').hidden, true);
  assert.equal(s.$('.picture-image').hasAttribute('src'), false);
});

test('only the bound Chat decorates the original publication and drops it on replacement', async t => {
  const s = boundShell(t);
  const reads = [];
  s.window.cc.webConnectionState = () => ({open:true, epoch:1});
  s.window.cc.promiseCheckins = async (...args) => {
    reads.push(args);
    return {type:'assistant.owed.checkins.ok', as_of:'2030-01-01T11:00:00Z',
      checkins:[{publication_key:'one', overdue:true, due_at:'2030-01-01T10:00:00Z'}]};
  };
  const select = s.window.PentacleChatStore.selectSessionDetail;
  const render = s.window.PentacleChatView.renderTranscriptTimelineHtml;
  s.window.PentacleChatStore.selectSessionDetail = (id, ...args) => id === binding.stream_id
    ? { transcriptItems:[{id:'agent-message', messageId:'publication:one'}] } : select(id, ...args);
  s.window.PentacleChatView.renderTranscriptTimelineHtml = (detail, unused, options) =>
    options?.streamId === binding.stream_id
      ? `<p data-transcript-key='["fixture:a","agent-message"]'>Update</p>`
      : render(detail, unused, options);
  await flush();
  s.choose('a');
  await eventually(() => s.$('.chat-card:not([hidden]) [data-transcript-key]'));
  assert.deepEqual(reads, []);
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  const row = await eventually(() => s.$('.chat-card:not([hidden]) .next-chat-machine[aria-label=Thread]')
    ?.closest('.chat-card').querySelector('[data-transcript-key]'));
  await eventually(() => row.querySelector('[data-check-in]'));
  assert.equal(row.textContent, 'OverdueUpdate');
  assert.equal(row.querySelectorAll('[data-check-in]').length, 1);
  assert.deepEqual(reads, [['a'.repeat(64), 'thread', threadWire.show.thread_id]]);
  s.rows[1].session_generation = 'replacement';
  s.update();
  await eventually(() => s.$('.thread-card:not([hidden]) .threads-history'));
  assert.equal(s.$('[data-check-in]'), null);
  assert.equal(s.calls.some(([name]) => name === 'send'), false);
});

test('a returned Chat shows each successor receipt only in its thread with the current overdue marker', async t => {
  const s = boundShell(t);
  const id = threadWire.show.thread_id;
  let refresh;
  const timeout = s.window.setTimeout.bind(s.window);
  s.window.setTimeout = (fn, ms, ...rest) => {
    if (ms === 5000) refresh = fn;
    return timeout(fn, ms, ...rest);
  };
  const receipt = {thread_id:id, publication_key:'thread-post:' + id + ':delay',
    timestamp:'2026-05-13T12:00:01Z', text:'Successor delay', author:'fixture:successor'};
  const done = {...receipt, publication_key:'thread-post:' + id + ':done', text:'Successor result'};
  const show = s.window.cc.threadShow;
  s.window.cc.threadShow = async (...args) => ({...await show(...args),
    promise_receipts:[receipt, receipt, {...receipt, thread_id:'other', publication_key:'wrong', text:'Other thread'}]});
  s.window.cc.webConnectionState = () => ({open:true, epoch:1});
  s.window.cc.promiseCheckins = async () => ({type:'assistant.owed.checkins.ok', as_of:'2030-01-01T11:00:00Z',
    checkins:[{publication_key:receipt.publication_key, overdue:true, due_at:'2030-01-01T10:00:00Z'}]});
  const select = s.window.PentacleChatStore.selectSessionDetail;
  const render = s.window.PentacleChatView.renderTranscriptTimelineHtml;
  s.window.PentacleChatStore.selectSessionDetail = (stream, ...args) => stream === binding.stream_id
    ? {transcriptItems:[{id:'agent-message', messageId:'publication:original', text:'Native opening'}]} : select(stream, ...args);
  s.window.PentacleChatView.renderTranscriptTimelineHtml = (detail, unused, options) =>
    options?.streamId === binding.stream_id ? detail.transcriptItems.map(row =>
      "<p data-transcript-key='" + JSON.stringify([binding.stream_id,row.id]) + "'>" + row.text + "</p>").join('')
      : render(detail, unused, options);
  await flush();
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  const card = await eventually(() => s.$('.chat-card:not([hidden]) .next-chat-machine[aria-label=Thread]')?.closest('.chat-card'));
  const texts = () => Array.from(card.querySelectorAll('[data-transcript-key]'), row => row.textContent);
  await eventually(() => texts().includes('Native opening'));
  assert.deepEqual(texts().map(x => x.replace(/^Overdue/,'')), ['Native opening','Successor delay']);
  await eventually(() => texts().includes('OverdueSuccessor delay'));
  s.window.cc.threadShow = async (...args) => ({...await show(...args), promise_receipts:[receipt,done]});
  s.window.cc.promiseCheckins = async () => ({type:'assistant.owed.checkins.ok', as_of:'2030-01-01T12:00:00Z', checkins:[]});
  await refresh();
  await eventually(() => texts().includes('Successor result') && !card.querySelector('[data-check-in]'));
  assert.deepEqual(texts(), ['Native opening','Successor delay','Successor result']);
  s.rows[1].session_generation = 'replacement';
  s.update();
  await eventually(() => s.$('.thread-card:not([hidden]) .threads-history'));
  assert.equal(s.$('.chat-card:not([hidden]) [data-check-in]'), null);
});

async function manualChange(t) {
  const s = boundShell(t), lead = { stream_id: 'fixture:b', generation: 'generation-b' };
  s.rows[2].display_name = 'Blair';
  let poll;
  const timer = s.window.setTimeout.bind(s.window);
  s.window.setTimeout = (fn, delay, ...args) => delay === 5000 ? (poll = fn, 123456) : timer(fn, delay, ...args);
  await flush();
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  await eventually(() => s.$('.chat-card:not([hidden]) .next-chat-machine[aria-label=Thread]'));
  draft(s, '.chat-card:not([hidden])', 'Unsent for Alex');
  const box = () => s.shown()[0]?.querySelector('[data-next-message]');
  const restore = () => [...s.shown()[0].querySelectorAll('button')].find(b => b.textContent === 'Restore draft');
  const tick = async (show, stopped = false) => {
    s.window.cc.threadShow = typeof show === 'function' ? show : async () => show;
    const fire = await eventually(() => poll); poll = null;
    await fire(); if (!stopped) await eventually(() => poll);
    for (let i = 0; i < 8; i++) await flush();
  };
  const ready = { ...threadWire.show, lead, append_protocol: 'composite_v2', pending_protocol: 'composite_v2', append_target: null };
  return { ...s, tick, box, restore, ready };
}

test('manual lead change inside an open Chat keeps history and offers the unsent draft only by explicit choice', async t => {
  const s = await manualChange(t);
  s.rows.splice(1, 1); s.inventory();
  await s.tick({ ...threadWire.show, lead: binding, lead_qualifies: false, append_target: null });
  assert.equal(s.box(), null);
  await s.tick(s.ready);
  const input = await eventually(s.box);
  assert.equal(input.value, '');
  assert.match(s.shown()[0].textContent, /Blair is now leading/);
  assert.ok(s.shown()[0].querySelector('.threads-history .thread-inner')?.textContent);
  s.restore().click();
  await eventually(() => input.value === 'Unsent for Alex');
  assert.equal(s.appends.length, 0);
  input.dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await eventually(() => s.appends.length);
  assert.deepEqual(s.appends.map(p => [p.type, p.input]), [['thread_ledger.thread.append.v2', 'Unsent for Alex']]);
  assert.equal(s.calls.some(([name]) => name === 'send'), false);
});

test('manual lead change never overwrites a newer draft or restores after the destination changes', async t => {
  const s = await manualChange(t);
  await s.tick(s.ready);
  await eventually(s.box);
  const restore = s.restore();
  draft(s, '.thread-card', 'Newer'); restore.click(); await flush();
  assert.equal(s.box().value, 'Newer');
  draft(s, '.thread-card', '');
  s.window.cc.threadShow = async () => ({ ...s.ready, lead: { ...s.ready.lead, generation: 'changed' } });
  restore.click();
  for (let i = 0; i < 10; i++) await flush();
  assert.equal(s.box().value, '');
  assert.equal(s.appends.length, 0);
});

test('manual lead change waits out an unavailable read and rejects a conflicting live generation', async t => {
  const s = await manualChange(t);
  s.rows.splice(1, 1); s.inventory();
  await s.tick(() => { throw Object.assign(new Error('timeout'), { code: 'thread_read_timeout' }); });
  assert.equal(s.box(), null);
  s.rows[1].session_generation = 'different'; s.inventory();
  await s.tick(s.ready);
  assert.equal(s.box(), null);
  s.rows.splice(1, 1); s.inventory();
  await s.tick(s.ready);
  await eventually(s.box);
  assert.match(s.shown()[0].textContent, /A new agent is now leading/);
  assert.doesNotMatch(s.shown()[0].textContent, /fixture:b|generation-b/);
  assert.equal(s.appends.length, 0);
});

test('manual lead change discards a ready reply after disconnect', async t => {
  const s = await manualChange(t);
  let resolve;
  const late = new Promise(done => { resolve = done; });
  await s.tick({ ...threadWire.show, lead: binding, lead_qualifies: false, append_target: null });
  let requested = false;
  const stopped = s.tick(() => { requested = true; return late; }, true);
  await eventually(() => requested);
  s.disconnect(); resolve(s.ready); await stopped;
  assert.equal(s.$('.thread-card [data-next-message]'), null);
  assert.equal(s.appends.length, 0);
  assert.equal(s.calls.some(([name]) => name === 'send'), false);
});

test('manual lead change on reopen keeps the scoped draft and cancels a late restore when typing starts', async t => {
  const s = await manualChange(t);
  s.disconnect();
  s.window.cc.threadShow = async () => s.ready;
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  const restore = await eventually(s.restore);
  assert.equal(s.box().value, '');
  let finish;
  s.window.cc.threadShow = () => new Promise(resolve => { finish = resolve; });
  restore.click();
  await eventually(() => finish);
  draft(s, '.thread-card', 'Keep my new words');
  finish(s.ready);
  for (let i = 0; i < 10; i++) await flush();
  assert.equal(s.box().value, 'Keep my new words');
  assert.equal(s.appends.length, 0);
});

test('manual lead change refresh retires a withdrawn grant and label without requiring a Send click', async t => {
  const s = await manualChange(t);
  await s.tick(s.ready);
  await eventually(s.box);
  const input = draft(s, '.thread-card', 'Keep these words');
  const send = s.shown()[0].querySelector('[data-next-send]');
  await eventually(() => !send.disabled);
  let reads = 0;
  await s.tick(() => {
    reads++;
    return { ...s.ready, lead: null, lead_qualifies: false, append_protocol: 'composite_v1' };
  });
  assert.equal(reads, 1);
  assert.equal(send.disabled, true);
  assert.doesNotMatch(s.shown()[0].textContent, /Blair is now leading/);
  assert.equal(s.restore(), undefined);
  assert.ok(s.shown()[0].querySelector('.threads-history .thread-inner')?.textContent);
  assert.equal(s.box(), input);
  assert.equal(input.value, 'Keep these words');
  send.click(); await flush();
  assert.equal(s.appends.length, 0);
});

test('manual lead change refresh serializes a failed poll with Send and resumes only on a fresh grant', async t => {
  const s = await manualChange(t);
  await s.tick(s.ready);
  await eventually(s.box);
  const input = draft(s, '.thread-card', 'My pending words');
  const send = s.shown()[0].querySelector('[data-next-send]');
  await eventually(() => !send.disabled);
  let reject, reads = 0;
  const poll = s.tick(() => {
    reads++;
    return new Promise((resolve, fail) => { reject = fail; });
  });
  await eventually(() => reject);
  send.click(); await flush();
  assert.equal(reads, 1);
  reject(Object.assign(new Error('timeout'), { code: 'thread_read_timeout' }));
  await poll;
  assert.equal(send.disabled, true);
  assert.equal(s.appends.length, 0);
  assert.equal(input.value, 'My pending words');
  await s.tick(s.ready);
  assert.equal(input, s.box());
  assert.equal(send.disabled, false);
  assert.match(s.shown()[0].textContent, /Blair is now leading/);
  assert.equal(s.appends.length, 0);
});

test('manual lead change refresh waits for an earlier restore check and retires its grant', async t => {
  const s = await manualChange(t);
  await s.tick(s.ready);
  await eventually(s.box);
  let resolve, reads = 0;
  s.window.cc.threadShow = () => new Promise(done => { resolve = done; });
  s.restore().click();
  await eventually(() => resolve);
  const poll = s.tick(() => {
    reads++;
    return { ...s.ready, lead: null, lead_qualifies: false, append_protocol: 'composite_v1' };
  });
  await flush(); assert.equal(reads, 0);
  resolve(s.ready);
  await poll;
  assert.equal(reads, 1);
  assert.equal(s.box().value, 'Unsent for Alex');
  assert.equal(s.shown()[0].querySelector('[data-next-send]').disabled, true);
  assert.doesNotMatch(s.shown()[0].textContent, /Blair is now leading/);
  assert.equal(s.appends.length, 0);
});

// These controls exercise the actual shell-owned Chat and ledger faces. The
// daemon replies, socket identity, lane inventory and draft storage are synthetic.
function filingShell(t, native, link = false) {
  const row = threadWire.list.threads[0], id = row.thread_id;
  const filed = (sequence, home_lane = 'lane-one', color_key = 'cyan') => ({ sequence, home_lane, color_key });
  const inventory = (...lanes) => ({ lanes: lanes.map(lane => ({ title: 'Twin', state: 'active',
    ...(typeof lane === 'string' ? { lane_id: lane } : lane) })) });
  let listFiling = filed(5), showFiling = filed(5), disconnect, delayed = false, epoch = 1, open = true;
  let namespace = 'a'.repeat(64), nativeChat = binding, otherShown = false;
  const timers = new Map();
  const pending = [], appends = [], timelineRows = threadWire.timeline.entries.slice();
  const context = () => ({ ...threadWire.show, filing: showFiling,
    ...(native ? { ...(nativeChat ? { chat: nativeChat } : {}), lead: nativeChat, lead_qualifies: !!nativeChat,
      append_protocol: 'composite_v2', append_target: null } : {}) });
  const s = openShell(t, 1440, null, false, window => {
    useRealChatView(window);
    if (native) {
      const nativeRows = [{ id: 'opening', kind: 'ASSIST_TEXT', tone: 'assistant', displayRule: 'bubble:assistant', text: 'Synthetic native opening' }];
      const select = window.PentacleChatStore.selectSessionDetail, send = window.PentacleChatStore.sendTurn;
      window.PentacleChatStore.selectSessionDetail = stream => stream === binding.stream_id
        ? { streamId: stream, transcriptItems: nativeRows } : select(stream);
      window.PentacleChatStore.sendTurn = (stream, text, ...args) => {
        nativeRows.push({ id: 'message-' + nativeRows.length, kind: 'USER', isUser: true, tone: 'user', displayRule: 'bubble:user', text });
        return send(stream, text, ...args);
      };
    }
    const timeout = window.setTimeout.bind(window);
    // The filing poll and the history verification deadline both use five seconds.
    // Cancelling the deadline must leave the scheduled poll intact.
    const clear = window.clearTimeout.bind(window);
    let nextTimer = -1;
    window.setTimeout = (fn, ms, ...args) => {
      if (ms !== 5000) return timeout(fn, ms, ...args);
      const id = nextTimer--;
      timers.set(id, () => fn(...args));
      return id;
    };
    window.clearTimeout = id => { if (!timers.delete(id)) clear(id); };
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    const sessions = window.PentacleChatStore.getState().sessions;
    sessions[1].session_generation = binding.generation;
    if (link) {
      sessions[0].capabilities = { protected_home_v1: true };
      window.history.replaceState(null, '', '/next/?thread=' + id);
    }
    Object.assign(window.cc, {
      getChatStreamState: async () => ({ connected: true, state_version: 1, sessions,
        work_lanes: inventory('lane-one', 'lane-two') }),
      webConnectionState: () => ({ open, epoch }), onDisconnect(fn) { disconnect = fn; },
      async threadScopeGet() { return open ? { namespace, connectionGeneration: String(epoch) } : null; },
      async threadHomeResolve() { throw new Error('thread_not_found'); },
      async threadList(_scope, view) {
        return { ...threadWire.list, view, threads: [{ ...row, filing: listFiling },
          { ...row, thread_id: 'other-thread', canonical_thread_id: 'other-thread', title: 'Other', filing: filed(1, 'lane-two', 'rose') }] };
      },
      async threadShow(_scope, threadId) {
        if (threadId !== id) {
          otherShown = true;
          return { ...threadWire.show, thread_id: threadId, canonical_thread_id: threadId,
            title: 'Other', filing: filed(1, 'lane-two', 'rose') };
        }
        const reply = context();
        return delayed ? new Promise(resolve => pending.push(() => resolve(reply))) : reply;
      },
      async threadTimeline() { return { ...threadWire.timeline, entries: timelineRows }; },
      async threadAppend(_scope, frame) {
        appends.push(frame);
        timelineRows.unshift({ ...threadWire.timeline.entries.find(row => row.subject_kind === 'operator_message'),
          subject_id: 'input-' + frame.request_id, request_id: frame.request_id, happened_at: '2026-12-21T00:00:00Z',
          text: frame.input, opening_words: frame.input, full_text: true, source_missing: false });
        return { ...threadWire.append, request_id: frame.request_id };
      },
      async threadStatus(_scope, _id, original, request) { return { type: 'thread_ledger.thread.append.status.ok',
        thread_id: id, original_request_id: original, request_id: request, state: 'admitted', dispatch_id: threadWire.append.dispatch_id }; },
    });
  });
  const canvas = () => s.$('.chat-card:not([hidden]) .thread');
  const headerMark = () => s.$('.chat-card:not([hidden]) :is(.next-chat-machine[data-hue],.threads-mark-wrap[data-hue])');
  const hue = () => { const key = headerMark()?.getAttribute('data-hue'); return key && key !== 'neutral' ? key : null; };
  const overview = async () => {
    s.$('[aria-label=Threads]').click();
    return eventually(() => s.$(`.popover:not([hidden]) [data-thread-id="${id}"]`));
  };
  return { ...s, id, filed, pending, appends, canvas, headerMark, hue, overview, otherShown: () => otherShown,
    async select() { if (!link) (await overview()).click();
      await eventually(() => timers.size && canvas() && s.$('.chat-card:not([hidden]) [data-next-message]')); },
    setList(value) { listFiling = value; }, setShow(value) { showFiling = value; },
    setNativeChat(value) { nativeChat = value; },
    delay(value) { delayed = value; },
    async refresh() {
      assert.ok(timers.size, 'a refresh is scheduled');
      await Promise.all([...timers].map(([id, fire]) => timers.delete(id) && fire()));
      await flush();
    },
    setInventory(...ids) { s.frame({ type: 'work_lanes.inventory', ...inventory(...ids) }); },
    disconnect() { open = false; disconnect({ epoch }); epoch++; },
    otherAccount() { namespace = 'b'.repeat(64); open = true; },
  };
}

for (const native of [false, true]) {
  const route = native ? 'registered Chat' : 'ledger detail';
  for (const clear of [true, false]) {
    test(`${route} immediately neutralizes a newer overview ${clear ? 'clear' : 'move'} before a delayed show`, async t => {
      const s = filingShell(t, native);
      await s.select(); await eventually(() => s.hue() === 'cyan');
      const canvas = s.canvas(), input = draft(s, '.chat-card:not([hidden])', 'Keep this synthetic draft');
      input.focus(); reader(s, canvas)(90);
      const old = s.refresh; s.delay(true); const pending = old();
      await eventually(() => s.pending.length);
      s.setList(clear ? s.filed(6, null, 'gray') : s.filed(6, 'lane-two', 'chartreuse'));
      const listRow = await s.overview();
      assert.equal(listRow.getAttribute('data-hue'), clear ? 'neutral' : 'chartreuse');
      assert.equal(s.hue(), null, 'overview must neutralize the still-mounted detail');
      s.pending.shift()(); await pending;
      assert.equal(s.hue(), null, 'late N show cannot reintroduce a stale hue');
      s.$('[aria-label=Threads]').click();
      s.delay(false);
      s.setShow(clear ? s.filed(6, null, 'gray') : s.filed(6, 'lane-two', 'chartreuse'));
      await s.refresh();
      assert.equal(s.hue(), clear ? null : 'chartreuse');
      assert.equal(s.canvas(), canvas);
      assert.equal(s.$('.chat-card:not([hidden]) [data-next-message]'), input);
      assert.equal(input.value, 'Keep this synthetic draft');
      assert.equal(canvas.scrollTop, 90);
      // The reverse completion order keeps the newer authorized show.
      s.setShow(s.filed(7, 'lane-one', 'mint')); await s.refresh();
      assert.equal(s.hue(), 'mint');
      await s.overview(); assert.equal(s.hue(), 'mint');
    });
  }

  test(`${route} discards late filing from another selected thread`, async t => {
    const s = filingShell(t, native);
    await s.select(); await eventually(() => s.hue() === 'cyan');
    s.setShow(s.filed(6, 'lane-one', 'mint')); s.delay(true);
    const pending = s.refresh(); await eventually(() => s.pending.length);
    await s.overview();
    s.$('.popover [data-thread-id=other-thread]').click();
    await eventually(() => s.otherShown() && s.hue() === 'rose');
    s.pending.shift()(); await pending;
    assert.equal(s.hue(), 'rose');
    assert.match(s.$('.chat-card:not([hidden]) .next-chat-title').textContent, /Other/);
  });

  test(`${route} direct link uses all canonical hues, retains draft/focus, and clears on invalidation`, async t => {
    const s = filingShell(t, native, true);
    await s.select(); await eventually(() => s.hue() === 'cyan');
    const canvas = s.canvas(), input = draft(s, '.chat-card:not([hidden])', 'One synthetic send');
    input.focus(); reader(s, canvas)(90);
    const { palette } = require('../pentacle-chat-core/lane_hues.json');
    for (const { key, hex } of palette) {
      s.setShow(s.filed(5, 'lane-one', key)); await s.refresh();
      assert.equal(s.hue(), key);
      assert.equal(s.headerMark().style.getPropertyValue('--thread-lane-color'), hex);
      for (const surface of s.window.document.querySelectorAll('.chat-card:not([hidden]) :is(.thread,.thread-status-panel)')) {
        assert.equal(surface.style.getPropertyValue('--thread-lane-color'), '');
        assert.equal(surface.closest('[data-hue]'), null, 'surface must not inherit a thread lane hue');
      }
      assert.equal(s.canvas(), canvas);
      assert.equal(s.$('.chat-card:not([hidden]) [data-next-message]'), input);
      assert.equal(input.value, 'One synthetic send');
      assert.equal(s.window.document.activeElement, input);
      assert.equal(canvas.scrollTop, 90);
    }
    const lane = hue => ({ lane_id: 'lane-one', hue });
    s.setInventory(lane('chartreuse'), 'lane-two'); assert.equal(s.hue(), 'chartreuse');
    s.delay(true); const oldHue = s.refresh(); await eventually(() => s.pending.length);
    s.setInventory(lane('cyan'), 'lane-two'); assert.equal(s.hue(), null, 'new inventory hue neutralizes stale show');
    s.pending.shift()(); await oldHue; assert.equal(s.hue(), null);
    s.delay(false); s.setShow(s.filed(5)); await s.refresh(); assert.equal(s.hue(), 'cyan');
    s.setShow(s.filed(5, 'lane-one', 'rose')); await s.refresh();
    assert.equal(s.hue(), 'rose', 'new contextual resolution wins over an older inventory hue');
    s.setInventory(lane('cyan'), { lane_id: 'lane-two', title: 'Other twin' }); assert.equal(s.hue(), 'rose');
    s.setInventory('lane-one', 'lane-two'); assert.equal(s.hue(), null, 'withdrawn inventory hue requires a fresh read');
    await s.refresh(); assert.equal(s.hue(), 'rose');
    s.setInventory('lane-two'); assert.equal(s.hue(), null);
    s.setInventory('lane-one', 'lane-two'); assert.equal(s.hue(), 'rose');
    for (const sequence of [-1, 1.5, Number.MAX_SAFE_INTEGER + 1, undefined, true, '5']) {
      s.setShow(s.filed(sequence)); await s.refresh(); assert.equal(s.hue(), null);
      s.setShow(s.filed(4)); await s.refresh(); assert.equal(s.hue(), null);
      s.setShow(s.filed(5)); await s.refresh(); assert.equal(s.hue(), 'cyan');
    }
    s.setShow(s.filed(5, 'lane-two', 'rose')); await s.refresh(); assert.equal(s.hue(), null);
    await s.refresh(); assert.equal(s.hue(), 'rose');
    // Focus refresh is a contextual read and retains the same mounted draft.
    s.setShow(s.filed(6, 'lane-two', 'sky'));
    s.window.dispatchEvent(new s.window.Event('focus'));
    await eventually(() => s.hue() === 'sky');
    const full = s.$('.chat-card:not([hidden]) .fullscreen'); full.click();
    assert.equal(s.hue(), 'sky'); assert.equal(s.canvas(), canvas);
    full.click(); assert.equal(s.hue(), 'sky');
    if (native) input.dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    else s.$('.chat-card:not([hidden]) [data-next-send]').click();
    await eventually(() => native ? s.calls.some(([kind]) => kind === 'send') : s.appends.length);
    assert.equal(native ? s.calls.filter(([kind]) => kind === 'send').length : s.appends.length, 1);
    if (native) s.update();
    await s.refresh();
    assert.equal([...canvas.querySelectorAll('.slot-chat-user-bubble')].filter(n => n.textContent === 'One synthetic send').length, 1);
    s.delay(true); const pending = s.refresh(); await eventually(() => s.pending.length);
    s.disconnect(); assert.equal(s.hue(), null);
    s.otherAccount(); s.pending.shift()(); await pending;
    assert.equal(s.hue(), null);
    s.choose('b'); assert.equal(s.hue(), null, 'standalone Chat is neutral');
  });
}

test('registered Chat binding loss immediately hides stale header hue from both faces until a current show verifies the ledger route', async t => {
  const s = filingShell(t, true);
  await s.select(); await eventually(() => s.hue() === 'cyan');
  s.delay(true); const pending = s.refresh(); await eventually(() => s.pending.length);
  s.rows[1].session_generation = 'replacement'; s.inventory();
  await eventually(() => s.$('.thread-card:not([hidden]) .threads-history'));
  assert.equal(s.hue(), null);
  s.pending.shift()(); await pending; assert.equal(s.hue(), null);
  s.delay(false); s.setShow(s.filed(6, 'lane-one', 'mint')); await s.refresh();
  assert.equal(s.hue(), null, 'a show still naming the missing generation cannot paint its fallback');
  s.setNativeChat(null); await s.refresh(); assert.equal(s.hue(), null);
  await s.refresh(); assert.equal(s.hue(), 'mint');
});

test('Threads popover immediately reprojects lane titles from authorized shell inventory', async t => {
  const reads = [];
  const row = threadWire.list.threads[0];
  const s = openShell(t, 1440, null, false, window => {
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    Object.assign(window.cc, {
      async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
      async threadList(scope, view) {
        reads.push(view); return { ...threadWire.list, view, threads: [
          { ...row, filing: { home_lane: 'fixture-a', color_key: 'gray' } },
          { ...row, thread_id: 'other', canonical_thread_id: 'other', title: 'Second', filing: { home_lane: 'fixture-b', color_key: 'gray' } },
        ] };
      },
    });
  });
  await flush();
  const lane = (id, title) => ({ lane_id: id, title, state: 'active' });
  const inventory = title => ({ lanes: [lane('fixture-a', title), lane('fixture-b', 'Original')] });
  s.frame({ connected: true, state_version: 1, work_lanes: inventory('Original') });
  s.$('button[aria-label="Threads"]').click();
  for (let i = 0; i < 80 && !s.$('.threads-row'); i++) await flush();
  s.$('.threads-tabs button:last-child').click();
  const headings = () => [...s.window.document.querySelectorAll('.threads-group-name')].map(n => n.textContent);
  assert.deepEqual(headings(), ['Original', 'Original']);
  s.frame({ type: 'work_lanes.inventory', ...inventory('Renamed') });
  assert.deepEqual(headings(), ['Renamed', 'Original']);
  s.frame({ connected: true, state_version: 2 });
  assert.deepEqual(headings(), ['Lane unavailable', 'Lane unavailable']);
  assert.deepEqual(reads, ['open_attention']);
});

for (const closed of [false, true]) {
  test(`thread Design preview opens the exact screen ${closed ? 'from a finished thread link' : 'after a live history refresh'}`, async t => {
    const wire = threadWire, id = wire.show.thread_id, sha = 'b'.repeat(64), revision = 'a'.repeat(64);
    const row = { ...wire.timeline.entries[0], text: 'Review the phone screen', opening_words: 'Review the phone screen',
      dashboard_link: { dashboard: 'design', target: { project_id: 'example', design_id: 'orders', view_id: 'phone' },
        title: 'Phone screen', subtitle: 'Orders', revision_id: revision }, attachments: [{ key: sha, mime: 'image/png' }] };
    let entries = closed ? [row] : [], poll;
    const fetches = [];
    const s = openShell(t, 1440, null, false, window => {
      useRealChatView(window);
      Object.assign(window.PentacleChatCore, require('../pentacle-chat-core/src/services/dashboardLinks.ts'));
      window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
      if (closed) {
        window.history.replaceState(null, '', '/next/?thread=' + id);
        window.PentacleChatStore.getState().sessions[0].capabilities = { protected_home_v1: true };
      }
      const set = window.setTimeout.bind(window);
      window.setTimeout = (fn, ms) => { if (ms === 5000) { poll = fn; return 0; } return set(fn, ms); };
      window.fetch = async url => {
        const project = { id: 'example', title: 'Example', revision_id: revision,
          manifest: { views: ['home', 'phone'].map(view => ({ id: view, title: view, screenshots: [{ path: `screenshots/${view}.png` }] })) },
          designs: [{ id: 'orders', title: 'Orders', nodes: ['home', 'phone'].map((view, i) => ({ type: 'screen', view,
            title: view, x: i * 500, y: 0, w: 400, h: 800 })) }] };
        if (url === '/api/designs/example/' + revision) return Response.json({ project_id: project.id, title: project.title,
          revision_id: revision, complete: true, views: project.manifest.views, designs: project.designs });
        if (url !== '/api/designs') throw new Error('Fixture catalog only');
        return Response.json({ schema: 'design-catalog.v1', projects: [project] });
      };
      Object.assign(window.cc, {
        async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
        async threadHomeResolve() { throw new Error('thread_not_found'); },
        async threadList(scope, view) { return closed ? { ...wire.list, view, threads: [] } : wire.list; },
        async threadShow() { return closed ? { ...wire.show, state: 'finished' } : wire.show; },
        async threadTimeline(_scope, _id, after) {
          const rows = after ? [] : entries, last = rows.at(-1);
          return { ...wire.timeline, entries: rows, next_key: last ? [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] : null };
        },
        async chatFetchBlob(key) { fetches.push(key); return { ok: true, content_b64: 'fixture' }; },
      });
    });
    if (!closed) {
      s.$('[aria-label=Threads]').click();
      (await eventually(() => s.$('.popover .threads-row'))).click();
      await eventually(() => poll);
      entries = [row];
      await poll();
    }
    const button = await eventually(() => s.$('.thread-card [data-next-design-link]'));
    const image = button.querySelector('img');
    image.dispatchEvent(new s.window.Event('error'));
    await eventually(() => image.getAttribute('src')?.startsWith('data:image/png;base64,'));
    image.dispatchEvent(new s.window.Event('load'));
    assert.equal(image.parentElement.hidden, false);
    assert.deepEqual(fetches, [sha]);
    button.click();
    await eventually(() => s.window.location.pathname + s.window.location.search === '/next/design/example/orders/phone?rev=' + revision);
    await eventually(() => s.$('.design-screen.is-current[data-view="phone"]'));
    assert.equal(s.$('.design-card').hidden, false);
  });
}

test('ordinary thread picker dismisses with trigger focus, restores browse state, and opens a full pane without changing the other draft', async t => {
  const s = filingShell(t, false);
  await flush(); s.choose('b');
  const original = draft(s, '[data-pane=chat]', 'Draft for the other chat');
  const trigger = s.$('[aria-label=Threads]'), popup = s.$('.popover');
  await s.overview();
  assert.equal(popup.querySelector('.threads-tabs button:first-child').getAttribute('aria-pressed'), 'true');
  popup.querySelector('.threads-tabs button:last-child').click();
  const firstGroup = popup.querySelector('.threads-group');
  if (firstGroup.getAttribute('aria-expanded') !== 'true') firstGroup.click();
  popup.querySelector('.threads-list').scrollTop = 39;
  s.$('.rail').dispatchEvent(new s.window.MouseEvent('click', { bubbles: true }));
  assert.equal(popup.hidden, true);
  assert.equal(s.window.document.activeElement, trigger);
  assert.equal(original.value, 'Draft for the other chat');
  await s.overview();
  assert.equal(popup.querySelector('.threads-tabs button:last-child').getAttribute('aria-pressed'), 'true');
  assert.equal(popup.querySelector('.threads-list').scrollTop, 39);
  popup.querySelector('.threads-group').focus();
  s.window.document.activeElement.dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(popup.hidden, true);
  assert.equal(s.window.document.activeElement, trigger);
  assert.equal(original.value, 'Draft for the other chat');
  await s.select();
  assert.equal(popup.hidden, true);
  const face = s.$('.thread-card:not([hidden])');
  assert.ok(face);
  assert.equal(s.shown().length, 1);
  assert.equal(s.$('.pane').hidden, true);
  face.querySelector('[aria-label="Close"]').click();
  await flush();
  assert.equal(s.$('[data-pane=chat] [data-next-message]').value, 'Draft for the other chat');
});

test('QA probe: same-account reconnect preserves Lanes expansion and scroll', async t => {
  let epoch = 1, open = true, disconnect, reconnect;
  const source = require('../pentacle-chat-core/tests/fixtures/thread-list-preview-v1.json');
  const s = openShell(t, 390, null, false, window => {
    useRealChatView(window);
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    Object.assign(window.cc, {
      webConnectionState: () => ({open, epoch}),
      onDisconnect(fn) { disconnect = fn; },
      onReconnect(fn) { reconnect = fn; },
      async threadScopeGet() { return open ? { namespace: 'a'.repeat(64), connectionGeneration: String(epoch) } : null; },
      async threadList() { return source.list; }
    });
  });
  const trigger = s.$('[aria-label=Threads]');
  trigger.click();
  await eventually(() => s.$('.threads-row'));
  s.$('.threads-tabs button:last-child').click();
  const headings = () => [...s.window.document.querySelectorAll('.threads-group')];
  headings()[0].click();
  headings()[1].click();
  s.$('.threads-list').scrollTop = 73;
  open = false; disconnect({epoch});
  assert.equal(s.$('.popover').hidden, true);
  epoch++; open = true; reconnect({epoch});
  await flush(); await flush();
  trigger.click();
  await eventually(() => s.$('.threads-tabs'));
  await eventually(() => s.$('.threads-row'));
  const current = s.$('.threads-tabs button[aria-pressed=true]').textContent;
  assert.equal(current, 'Lanes');
  assert.equal(headings()[0].getAttribute('aria-expanded'), 'false');
  assert.equal(headings()[1].getAttribute('aria-expanded'), 'true');
  assert.equal(s.$('.threads-list').scrollTop, 73);
});

test('QA probe: delayed picker list cannot restore a thread denied in currently selected pane', async t => {
  const s = filingShell(t, false);
  await s.select();
  await eventually(() => s.$('.threads-detail [data-next-message]'));
  const cc = s.window.cc;
  const originalList = cc.threadList;
  let deliver;
  cc.threadList = async (...args) => {
    const reply = await originalList(...args);
    reply.threads[0] = {...reply.threads[0], waiting:true, status_preview:'Previously authorized progress'};
    return new Promise(resolve => { deliver = () => resolve(reply); });
  };
  s.$('[aria-label=Threads]').click();
  await eventually(() => deliver);
  cc.threadShow = async () => { throw Object.assign(new Error('Thread unavailable'), {code:'thread_not_found'}); };
  await s.refresh();
  assert.equal(s.$('.threads-detail [data-next-message]'), null, 'selected pane received denial');
  deliver();
  await flush(); await flush();
  await eventually(() => s.$('.popover .threads-row'));
  const popup = s.$('.popover');
  assert.equal(popup.querySelector('[data-thread-id="' + s.id + '"]'), null);
});

test('QA history: Assistant lane-name links follow current inventory without duplicating old links', async t => {
  const inventory = (...lanes) => ({ lanes: lanes.map(([lane_id,title]) => ({lane_id,title,state:'active'})) });
  const s = openShell(t,1440,null,false,window => {
    useRealChatView(window);
    const store=window.PentacleChatStore;
    const original=store.selectSessionDetail;
    store.selectSessionDetail=(id,...args)=> id==='fixture:assistant'
      ? {transcriptItems:[{id:'message',kind:'ASSIST_TEXT',tone:'assistant',displayRule:'bubble:assistant',text:'Alpha is ready. Alpha has details.'}]}
      : original(id,...args);
    window.cc.getChatStreamState=async()=>({connected:true,state_version:1,sessions:store.getState().sessions,work_lanes:inventory(['lane-a','Alpha'])});
  });
  const links=()=>[...s.window.document.querySelectorAll('.next-lane-name-link')];
  await eventually(()=>links().length===1);
  assert.equal(links()[0].dataset.laneId,'lane-a');
  s.frame({type:'work_lanes.inventory',...inventory(['lane-b','Alpha'])});
  await flush();await flush();
  console.log('Current Alpha target after inventory replacement',links().map(a=>[a.textContent,a.dataset.laneId]));
  assert.deepEqual(links().map(a=>[a.textContent,a.dataset.laneId]),[['Alpha','lane-b']]);
});

test('registered thread Status chip opens the single side panel without replacing Chat or its draft', async t => {
  const s = boundShell(t);
  const stamp = '2026-12-23T07:00:00Z';
  const source = { happened_at: stamp, subject_id: 'fixture-original', subject_kind: 'direct_message', subject_stream: binding.stream_id };
  const objective = { sequence: 1, kind: 'objective', text: 'Verify the new screen', saved_at: stamp, source };
  const check = { sequence: 2, kind: 'check', check_id: 'display', text: 'Display verified', state: 'met', saved_at: stamp, source };
  s.window.cc.threadSummary = async (_ns, thread_id, request_id) => ({ type: 'thread_ledger.thread.status.ok', thread_id, request_id,
    current: { objective, checks: [check], decisions: [], progress: null },
    freshness: { objective_present: true, last_visible_save_at: stamp, progress_at: null, operator_messages_since_save: 0 },
    events: [check, objective], next_before: null });
  const show = s.window.cc.threadShow;
  s.window.cc.threadShow = async (...args) => ({ ...await show(...args), waiting_for_operator: ['unmatched-question'] });
  await flush(); s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  const card = await eventually(() => s.$('.chat-card:not([hidden]) .next-chat-machine[aria-label=Thread]')?.closest('.chat-card'));
  const input = card.querySelector('[data-next-message]'); input.value = 'Draft stays'; input.dispatchEvent(new s.window.Event('input', { bubbles: true }));
  const chip = card.querySelector('.thread-status-chip');
  await eventually(() => !chip.querySelector('.thread-status-chip-attention').hidden);
  chip.click(); await eventually(() => card.querySelector('.thread-status-content').textContent.includes('Verify the new screen'));
  assert.equal(card.querySelectorAll('.thread-status-panel').length, 1);
  assert.equal(card.querySelector('.thread-status-panel').hidden, false);
  assert.equal(card.querySelector('.thread').hidden, false);
  assert.equal(card.querySelector('.composer-host').hidden, false);
  assert.equal(card.querySelector('[data-next-message]'), input);
  assert.equal(card.querySelector('.thread-status-ask'), null);
  assert.equal(card.querySelector('nav[aria-label="Thread views"]'), null);
  assert.equal(chip.querySelector('svg, [class*=ring]'), null);
  assert.equal(chip.querySelector('.thread-status-chip-close').hidden, false);
  chip.click(); assert.equal(card.querySelector('.thread-status-panel').hidden, true);
  assert.equal(input.value, 'Draft stays');
});

for (const heldReader of [false,true]) test(heldReader ? 'QA held reader revocation clears labels' : 'Assistant mounted reply labels use the real history fixture, exact older source and addressed native composer', async t => {
  const bundledCore = require('esbuild').buildSync({ entryPoints:[require.resolve('../pentacle-chat-core/src/index.ts')],
    bundle:true, format:'iife', globalName:'fixtureCore', platform:'node', write:false }).outputFiles[0].text;
  const core = new Function('require', bundledCore + '\nreturn fixtureCore;')(require);
  const capture = require('./fixtures/assistant-thread-origin-wire.json');
  const initial = capture[6], older = capture[3], correction = capture[14];
  const threadId = initial.events[0].raw.thread_origin.thread_id;
  const secondId = correction.events.at(-2).raw.thread_origin.thread_ids[0];
  const stream = initial.stream_id, native = {stream_id:'fixture:registered',generation:'generation-registered'};
  const lookup = id => ({
    ...threadWire.list.threads[0], thread_id:id, canonical_thread_id:id,
    title:id===threadId?'Music composer':'Weekend in Taos', filing:{...threadWire.list.threads[0].filing,mark:id},
  });
  const namespace = 'a'.repeat(64), scope = {namespace,connectionGeneration:'1'};
  const sessions = [
    { stream_id:stream, session_kind:'assistant_composite', session_generation:initial.session_generation,
      title:'Assistant', visibility:'visible', provider:'composite', host:'assistant', session_name:'assistant', online:true },
    { stream_id:native.stream_id, session_generation:native.generation, session_kind:'session',
      title:'Registered', visibility:'default', provider:'codex', host:'fixture', session_name:'registered', online:true },
  ];
  let model = {...core.initialPentacleStreamState,sessions};
  let allowed = true, changed = false, listReads = 0, nativeSends = [], historyCalls = [];
  const latestEvents = [initial.events[0], ...Array.from({length:63}, (_,index) => ({
    ...older.events[0], daemon_seq:index+5, message_id:'extra-'+index, optimistic_id:'extra-'+index, text:'Other input '+index,
    raw:{assistant_composite:true},
  }))];
  const strip = event => {const {thread_origin,...raw}=event.raw||{};return {...event,raw};};
  const s = openShell(t, 1440, null, false, window => {
    useRealChatView(window);
    homeGeometry(window);
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    const store = window.PentacleChatStore;
    Object.assign(store,{
      getState:()=>model, applyFrame(){}, selectSessionDetail:(id,opts)=>core.selectSessionDetail(model,id,{...opts,emitRenderTelemetry:false}),
      replaceThreadOrigins(id,page){model=core.replaceThreadOrigins(model,id,page);},
      sendTurn(id,text,attachments,options){
        nativeSends.push([id,text,options]); options?.registered?.onAdmitted(); return 'synthetic-optimistic';
      },
      setHistoryExpanded(){},setFocusedChatStreams(){},
    });
    Object.assign(window.cc,{
      getChatStreamState:async()=>({connected:true,sessions}),
      threadScopeGet:async()=>allowed?scope:null,
      threadList:async (_,view)=>{listReads++;return {...threadWire.list,view,threads:[lookup(threadId),lookup(secondId)]};},
      threadShow:async (_,id)=>{
        if(!allowed) throw new Error('Thread unavailable');
        return {...threadWire.show,...lookup(id),type:'thread_ledger.thread.show.ok',
          chat:native,lead:native,append_protocol:'composite_v2',append_target:null};
      },
      threadTimeline:async()=>threadWire.timeline,
      requestStreamEvents:async args=>{
        historyCalls.push(args);
        if(args.streamId!==stream) return {ok:true,complete:true,received:0,stream_id:args.streamId,exhausted:true};
        const events=args.beforeDaemonSeq?older.events:changed?correction.events:latestEvents;
        model=core.applyFetchedStreamEvents(model,events.map(strip),{requestedStreamId:stream});
        return {ok:true,complete:true,received:events.length,stream_id:stream,exhausted:events.length<64,
          nextBeforeDaemonSeq:Math.min(...events.map(event=>event.daemon_seq)),
          ...(args.includeThreadOrigins&&{originEvents:events})};
      },
    });
  });
  const quote = await eventually(()=>s.$('[data-assistant-thread-source]'));
  assert.equal(listReads,1);
  if (heldReader) {
    const scroller=s.$('[data-pane=assistant] .thread'), inner=scroller.querySelector('.thread-inner');
    const rows=()=>[...inner.querySelectorAll('[data-transcript-key]')];
    const rowHeight=100, height=400;
    Object.defineProperty(scroller,'clientHeight',{configurable:true,get:()=>height});
    Object.defineProperty(scroller,'scrollHeight',{configurable:true,get:()=>rows().length*rowHeight});
    scroller.getBoundingClientRect=()=>({top:0,bottom:height,left:0,right:500,width:500,height});
    const oldRect=s.window.Element.prototype.getBoundingClientRect;
    s.window.Element.prototype.getBoundingClientRect=function(){
      if(this.hasAttribute('data-transcript-key') && inner.contains(this)){
        const top=rows().indexOf(this)*rowHeight-scroller.scrollTop;
        return {top,bottom:top+rowHeight,left:0,right:500,width:500,height:rowHeight};
      }
      return oldRect.call(this);
    };
    scroller.scrollTop=scroller.scrollHeight-height;scroller.dispatchEvent(new s.window.Event('scroll'));
    scroller.scrollTop=300;scroller.dispatchEvent(new s.window.Event('scroll'));
    assert.equal(scroller.scrollTop,300);
    const old=rows()[3].dataset.transcriptKey;
    assert.ok(rows().length>32,'more than eight viewports');
    allowed=false;
    s.frame({type:'assistant.thread_origins.changed',stream_id:stream});
    await flush();await flush();await flush();
    console.log('held reading window', {rows:rows().length,scroll:scroller.scrollTop,source:!!s.$('[data-assistant-thread-source]'),label:!!s.$('.assistant-thread-reply'),oldStillVisible:rows().some(row=>row.dataset.transcriptKey===old)});
    assert.equal(s.$('[data-assistant-thread-source]'),null,'revocation must purge quote even if the old reading window is held');
    assert.equal(s.$('.assistant-thread-reply'),null);
    assert.ok(rows().some(row=>row.dataset.transcriptKey===old),'reading position remains on same occurrence');
    assert.equal(scroller.scrollTop,300);
    return;
  }
  assert.equal(historyCalls[0].includeThreadOrigins,true);
  const scroller=s.$('[data-pane=assistant] .thread');
  reader(s,scroller)(177);
  quote.click();
  await eventually(()=>s.$('.thread-source-highlight'));
  assert.ok(historyCalls.some(call=>call.beforeDaemonSeq===4 && call.includeThreadOrigins));
  s.$('.assistant-thread-source-back').click();
  assert.equal(scroller.scrollTop,177);
  assert.equal(s.$('.thread-source-highlight'),null);
  const homeDraft=draft(s,'[data-pane=assistant]','Assistant ordinary draft');
  s.$('[data-assistant-thread-reply]').click();
  const addressed=await eventually(()=>s.$('.assistant-thread-address [data-next-message]'));
  assert.notEqual(addressed,homeDraft);
  assert.equal(addressed.value,'');
  addressed.value='Native thread draft';addressed.dispatchEvent(new s.window.Event('input',{bubbles:true}));
  s.$('[aria-label="Cancel thread reply"]').click();
  await eventually(()=>s.$('[data-pane=assistant] [data-next-message]'));
  assert.equal(s.$('[data-pane=assistant] [data-next-message]').value,'Assistant ordinary draft');
  s.$('[data-assistant-thread-reply]').click();
  const reopened=await eventually(()=>s.$('.assistant-thread-address [data-next-message]'));
  assert.equal(reopened.value,'Native thread draft');
  s.$('.assistant-thread-address [data-next-send]').click();
  await eventually(()=>nativeSends.length);
  assert.equal(nativeSends.length,1);
  assert.deepEqual(nativeSends[0].slice(0,2),[native.stream_id,'Native thread draft']);
  assert.equal(typeof nativeSends[0][2].registered.verify,'function');
  await eventually(()=>!s.$('.assistant-thread-address'));
  assert.equal(s.$('[data-pane=assistant] [data-next-message]').value,'Assistant ordinary draft');

  changed=true;
  s.frame({type:'assistant.thread_origins.changed',stream_id:stream});
  await eventually(()=>s.$('.assistant-thread-input-labels.multiple'));
  assert.deepEqual([...s.window.document.querySelectorAll('.assistant-thread-input-labels.multiple [data-assistant-thread-open]')].map(node=>node.dataset.assistantThreadOpen),[secondId,threadId]);
  assert.equal(s.$('[data-assistant-thread-source]'),null);
  const selection=s.window.getSelection(), range=s.window.document.createRange();
  range.selectNodeContents(s.$('.assistant-thread-input-labels.multiple'));selection.removeAllRanges();selection.addRange(range);
  allowed=false;s.frame({type:'assistant.thread_origins.changed',stream_id:stream});
  await eventually(()=>!s.$('[data-assistant-thread-open]'));
  assert.equal(s.$('[data-pane=assistant] .thread-inner').dataset.rendered.includes('Music composer'),false);
});

for (const unknownDelivery of [false,true]) test(unknownDelivery ? 'QA addressed saved input keeps its unknown delivery row after the label closed and reopened' : 'Assistant saved-thread reply preserves its draft through Cancel and writes once using the existing scoped editor', async t => {
  const wire = threadWire, id = wire.show.thread_id, scope = {namespace:'a'.repeat(64),connectionGeneration:'1'};
  const stream = 'fixture:assistant', answer = { id:'assistant-answer', messageId:'publication:synthetic', daemonSeq:12,
    timestamp:'2026-12-23T07:00:00Z', kind:'ASSIST_TEXT', text:'Answer for this thread', displayRule:'bubble:assistant',
    tone:'assistant', isUser:false, threadOrigin:{direction:'from',threadId:id} };
  let authorized=true, linked=false, writes=[];
  const s=openShell(t,1080,null,false,window=>{
    useRealChatView(window);
    homeGeometry(window);
    window.indexedDB=require('./helpers/thread_indexed_db').fakeIndexedDB();
    const store=window.PentacleChatStore;
    Object.assign(store,{
      selectSessionDetail: requested => ({transcriptItems:requested===stream?[{...answer,...(!linked&&{threadOrigin:undefined})}]:[],remainingCount:0}),
      replaceThreadOrigins(_stream,page){linked=!!page&&authorized;},
    });
    Object.assign(window.cc,{
      threadScopeGet:async()=>authorized?scope:null,
      threadList:async()=>wire.list,
      threadShow:async(_,requested,protocol,mode)=>{
        assert.equal(requested,id);
        if(!authorized)throw Object.assign(new Error('Thread unavailable'),{code:'thread_unavailable'});
        assert.equal(protocol,'composite_v2');
        const shown={...wire.show,append_protocol:'composite_v2',append_target:null};
        return mode==='refresh' ? {...shown,append_protocol:undefined,read_reply_route:{kind:'record'}} : shown;
      },
      threadTimeline:async()=>wire.timeline,
      threadPending:async(_,requested,requestId)=>({type:'thread_ledger.thread.pending.v2.ok',thread_id:requested,request_id:requestId,pending:[],next_key:null}),
      threadStatusV2:async(_,requested,original,requestId)=>({type:'thread_ledger.thread.append.status.v2.ok',thread_id:requested,request_id:requestId,original_request_id:original,state:'unknown'}),
      threadAppend:async(_,payload)=>{writes.push(payload);if(unknownDelivery)throw new Error('synthetic receipt lost');return{type:'thread_ledger.thread.append.v2.ok',thread_id:payload.thread_id,request_id:payload.request_id,state:'saved',dispatch_id:'fixture-dispatch'};},
      requestStreamEvents:async args=>({ok:true,complete:true,stream_id:args.streamId,received:1,exhausted:true,originEvents:authorized?[answer]:[]}),
    });
  });
  await eventually(()=>s.$('[data-assistant-thread-reply]'));
  draft(s,'[data-pane=assistant]','Assistant draft stays');
  s.$('[data-assistant-thread-reply]').click();
  const first=await eventually(()=>s.$('.assistant-thread-address [data-next-message]'));
  first.value='Saved thread draft';first.dispatchEvent(new s.window.Event('input',{bubbles:true}));
  for(let i=0;i<10;i++)await flush();
  s.$('[aria-label="Cancel thread reply"]').click();
  assert.equal(s.$('[data-pane=assistant] [data-next-message]').value,'Assistant draft stays');
  s.$('[data-assistant-thread-reply]').click();
  const second=await eventually(()=>s.$('.assistant-thread-address [data-next-message]'));
  assert.equal(second.value,'Saved thread draft');
  assert.equal(s.$('.threads-detail'),null);
  s.$('.assistant-thread-address [data-next-send]').click();
  await eventually(()=>writes.length);
  assert.equal(writes.length,1);assert.equal(writes[0].thread_id,id);assert.equal(writes[0].input,'Saved thread draft');
  assert.equal(writes[0].type,'thread_ledger.thread.append.v2');
  assert.equal(s.calls.some(([action])=>action==='send'),false);
  await eventually(()=>!s.$('.assistant-thread-address'));
  assert.equal(s.$('[data-pane=assistant] [data-next-message]').value,'Assistant draft stays');
  if (unknownDelivery) {
    await eventually(()=>!s.$('.assistant-thread-address-error').hidden);
    assert.equal(s.$('.assistant-thread-delivery'),null);
    s.$('[data-assistant-thread-reply]').click();
    const restored=await eventually(()=>s.$('.assistant-thread-delivery .slot-chat-row[data-thread-request-id]'));
    assert.equal(restored.dataset.threadRequestId,writes[0].request_id);
    assert.match(restored.textContent,/Saved thread draft/);
    assert.ok(restored.querySelector('.slot-chat-send-status.is-sending'));
    assert.equal(restored.querySelector('.slot-chat-send-retry'),null,'unknown receipt is not a retry grant');
    assert.equal(writes.length,1,'reopen cannot resend a previous unknown input');
    return;
  }
  s.$('[data-assistant-thread-reply]').click();
  const third=await eventually(()=>s.$('.assistant-thread-address [data-next-message]'));
  assert.equal(third.value,'');
  third.value='Keep after denial';third.dispatchEvent(new s.window.Event('input',{bubbles:true}));
  for(let i=0;i<10;i++)await flush();
  authorized=false;
  s.$('.assistant-thread-address [data-next-send]').click();
  await eventually(()=>/unavailable|saved/i.test(s.$('.assistant-thread-address').textContent));
  assert.equal(writes.length,1);
});

test('a registered Chat send re-reads the exact binding before dispatch and keeps the draft on refusal', async t => {
  const s = boundShell(t);
  await flush();
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$('.popover .threads-row'))).click();
  await eventually(() => s.$('.chat-card:not([hidden]) .next-chat-machine[aria-label=Thread]'));
  const input = s.$('.chat-card:not([hidden]) [data-next-message]');
  input.value = 'addressed to this thread'; input.dispatchEvent(new s.window.Event('input', { bubbles: true }));
  let reads = 0;
  s.window.cc.threadShow = async () => {
    reads++;
    return { ...threadWire.show, chat: { stream_id: 'fixture:b', generation: 'generation-b' },
      lead: { stream_id: 'fixture:b', generation: 'generation-b' }, append_protocol: 'composite_v2', append_target: null };
  };
  s.$('.chat-card:not([hidden]) [data-next-send]').click(); await flush(); await flush();
  assert.ok(reads, 'Send made a fresh contextual read');
  assert.equal(s.calls.filter(call => call[0] === 'send').length, 0);
  assert.equal(input.value, 'addressed to this thread');
  assert.match(s.$('.chat-card:not([hidden]) .next-composer-error').textContent, /thread’s agent changed/);
});

// One shell with every place a message can be written. The routes share the
// same saved drafts, uploads and account; only the destination differs.
async function composerShell(t) {
  const savedId = threadWire.show.thread_id, registeredId = 'thr-' + '1'.repeat(32), createdId = 'thr-' + '2'.repeat(32);
  const agents = { [registeredId]: binding, [createdId]: { stream_id: 'fixture:b', generation: 'generation-b' } };
  const titles = { [savedId]: 'Saved thread', [registeredId]: 'Registered thread', [createdId]: 'Created thread' };
  const listed = [savedId, registeredId], uploads = [], microphones = [], writes = [];
  const wire = { heldUpload: null, heldWords: false, show: null, scope: { namespace: 'a'.repeat(64), connectionGeneration: '1' } };
  const row = id => ({ ...threadWire.list.threads[0], thread_id: id, canonical_thread_id: id, title: titles[id],
    filing: { ...threadWire.list.threads[0].filing, mark: id } });
  const answer = { id: 'assistant-answer', messageId: 'publication:synthetic', daemonSeq: 12, timestamp: '2026-12-23T07:00:00Z',
    kind: 'ASSIST_TEXT', text: 'Answer for this thread', displayRule: 'bubble:assistant', tone: 'assistant', isUser: false };
  wire.origin = savedId;
  const s = openShell(t, 1440, null, false, window => {
    useRealChatView(window);
    homeGeometry(window);
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    window.isSecureContext = true;
    window.localStorage.setItem('pentacle.next.mic', 'desk-mic');
    window.URL.createObjectURL = () => 'blob:local-only'; window.URL.revokeObjectURL = () => {};
    window.Image = class { naturalWidth = 12; naturalHeight = 10; set src(_) { queueMicrotask(() => this.onload()); } };
    window.navigator.mediaDevices = { addEventListener() {}, enumerateDevices: async () => [{ kind: 'audioinput', deviceId: 'desk-mic', label: 'Desk' }],
      getUserMedia: async constraints => { microphones.push(constraints.audio?.deviceId?.exact); return { getTracks: () => [] }; } };
    window.AudioContext = class { async resume() {} async close() {}
      createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
      createAnalyser() { return { getFloatTimeDomainData() {}, disconnect() {} }; } };
    window.MediaRecorder = class { static isTypeSupported() { return true; } start() {}
      stop() { this.ondataavailable({ data: new Blob(['audio']) }); this.onstop(); } };
    let linked = false;
    Object.assign(window.PentacleChatStore, {
      selectSessionDetail: id => ({ transcriptItems: id === 'fixture:assistant'
        ? [{ ...answer, ...(linked && { threadOrigin: { direction: 'from', threadId: wire.origin } }) }] : [], remainingCount: 0 }),
      replaceThreadOrigins(_stream, page) { linked = !!page; },
      sendTurn(stream, text, attachments, options) {
        writes.push([stream, text, attachments.length]); options?.registered?.onAdmitted(); return 'synthetic-optimistic';
      },
    });
    Object.assign(window.cc, {
      threadScopeGet: async () => wire.scope,
      threadList: async () => ({ ...threadWire.list, threads: listed.map(row), start_protocol: 'composite_v2', media_protocol: 'thread_media_v1', chat_spawn: true }),
      async threadShow(_scope, id, _protocol, mode) {
        const chat = agents[id];
        const shown = { ...threadWire.show, ...row(id), type: 'thread_ledger.thread.show.ok', append_protocol: 'composite_v2',
          append_target: null, media_protocol: 'thread_media_v1', ...(chat && { chat, lead: chat }) };
        if (wire.show) return wire.show(shown);
        return mode === 'refresh' && !chat ? { ...shown, append_protocol: undefined, read_reply_route: { kind: 'record' } } : shown;
      },
      threadTimeline: async () => ({ ...threadWire.timeline, entries: [], next_key: null }),
      threadPending: async (_scope, id, requestId) => ({ type: 'thread_ledger.thread.pending.v2.ok', thread_id: id, request_id: requestId, pending: [], next_key: null }),
      threadStatusV2: async (_scope, id, original, requestId) => ({ type: 'thread_ledger.thread.append.status.v2.ok', thread_id: id, request_id: requestId, original_request_id: original, state: 'answered', dispatch_id: 'fixture-dispatch' }),
      async threadAppend(_scope, frame) {
        writes.push([frame.thread_id, frame.input, frame.attachments?.length ?? 0]);
        return { type: 'thread_ledger.thread.append.v2.ok', thread_id: frame.thread_id, request_id: frame.request_id, state: 'saved', dispatch_id: 'fixture-dispatch' };
      },
      requestStreamEvents: async args => ({ ok: true, complete: true, stream_id: args.streamId, received: 1, exhausted: true, originEvents: [answer] }),
      chatUploadBlob(payload) {
        uploads.push(payload); const ok = { ok: true, blob_sha: 'a'.repeat(64) };
        return wire.heldUpload ? new Promise(resolve => { wire.heldUpload.push(() => resolve(ok)); }) : Promise.resolve(ok);
      },
      chatTranscribeBlob: () => new Promise((_, reject) => { wire.loseWords = () => reject(new Error('Synthetic failure')); }),
      chatSpawnCatalog: async () => ({ ok: true, catalog: { catalog_version: 'v1',
        profiles: { desktop_manual: { codex: ['model', 'high'] } }, models: { codex: { model: { efforts: ['high'] } } } } }),
      async threadSpawn(_scope, frame) {
        if (!listed.includes(createdId)) listed.push(createdId);
        return { type: 'thread_ledger.thread.spawn.ok', request_id: frame.request_id, thread_id: createdId, chat: agents[createdId] };
      },
    });
  });
  s.rows[1].session_generation = binding.generation; s.rows[2].session_generation = 'generation-b'; s.rows[3].session_generation = 'generation-c';
  const settle = async (turns = 12) => { for (let i = 0; i < turns; i++) await flush(); };
  const home = '[data-pane=assistant]', card = '.stage .chat-card:not([hidden])';
  const openThread = title => async () => {
    s.$('[aria-label=Threads]').click();
    (await eventually(() => [...s.window.document.querySelectorAll('.popover .threads-row')].find(node => node.textContent.includes(title)))).click();
    await eventually(() => s.$(card + ' .next-chat-title')?.textContent.includes(title) && s.$(card + ' [data-next-message]'));
  };
  const closeCard = async () => { [...s.$(card).querySelectorAll('.icon-button')].find(node => /^Close/.test(node.getAttribute('aria-label'))).click(); await settle(); };
  async function reply(id) {
    if (wire.origin !== id) { wire.origin = id; s.frame({ type: 'assistant.thread_origins.changed', stream_id: 'fixture:assistant' }); }
    (await eventually(() => s.$(`[data-assistant-thread-reply="${id}"]`))).click();
    await eventually(() => s.$('.assistant-thread-address [data-next-message]'));
  }
  const cancelReply = async () => { s.$('[aria-label="Cancel thread reply"]').click(); await settle(); };
  // A reply gives the box back to Home once its message has left. The next one starts with Reply again.
  async function labelClosed() {
    assert.equal(s.$('.assistant-thread-address'), null, 'the reply label closed');
    assert.equal(s.window.document.querySelectorAll(home + ' [data-next-message]').length, 1, 'Home has its box again');
    await this.open(); await settle();
  }
  // A thread's own box would take Home's place, so Reply waits until an unsent recording is sent or discarded.
  async function voiceKept() {
    (await eventually(() => s.$(`[data-assistant-thread-reply="${savedId}"]`))).click(); await settle();
    assert.equal(s.$('.assistant-thread-address'), null, 'Reply is refused');
    assert.equal(s.$('.assistant-thread-address-error:not([hidden])')?.textContent, 'Send or discard the recording first.');
    assert.equal(s.window.document.querySelectorAll(home + ' [data-next-voice-pending]').length, 1, 'the recording is still there');
    wire.loseWords();
    (await eventually(() => s.$(home + ' [data-next-voice-retry]') && s.$(home + ' [data-next-voice-discard]'))).click(); await settle();
  }
  const routes = {
    Home: { pane: home, to: 'fixture:assistant', open: async () => { if (s.$('.assistant-thread-address')) await cancelReply(); }, leave: () => reply(savedId), unsentVoice: voiceKept },
    agent: { pane: card, to: 'fixture:c', open: async () => { s.choose('c'); await settle(); }, leave: closeCard },
    'saved thread': { pane: card, to: savedId, open: openThread('Saved thread'), leave: closeCard },
    'registered thread': { pane: card, to: 'fixture:a', open: openThread('Registered thread'), leave: closeCard },
    'created thread': { pane: card, to: 'fixture:b', leave: closeCard, async open() {
      if (listed.includes(createdId)) return openThread('Created thread')();
      s.$('[aria-label=Threads]').click();
      (await eventually(() => s.$('.popover .next-chat-new:not([hidden])'))).click();
      (await eventually(() => s.$('.setup [data-set=provider]'))).click();
      s.$('.setup [data-set=model]').click(); s.$('.setup .start').click();
      await eventually(() => s.$(card + ' .next-chat-title')?.textContent.includes('Created thread') && s.$(card + ' [data-next-message]'));
    } },
    'saved thread from Home': { pane: home, to: savedId, open: () => reply(savedId), leave: cancelReply, sent: labelClosed },
    'registered thread from Home': { pane: home, to: 'fixture:a', open: () => reply(registeredId), leave: cancelReply, sent: labelClosed },
  };
  return { ...s, wire, writes, uploads, microphones, routes, settle, ids: { savedId, registeredId, createdId } };
}

async function writeThrough(s, route) {
  const trace = [], all = css => [...s.$(route.pane).querySelectorAll(css)], one = css => { assert.equal(all(css).length, 1, css); return all(css)[0]; };
  const type = text => { const input = one('[data-next-message]'); input.value = text; input.dispatchEvent(new s.window.Event('input', { bubbles: true })); return input; };
  const sent = from => s.writes.slice(from).map(([to, text, photos]) => [to === route.to, text, photos]);
  const note = (step, value) => trace.push([step, value]);
  await route.open(); await s.settle();
  note('one box, microphone and voice host', ['[data-next-message]', '[data-next-mic]:not([hidden])', '.voice-host'].map(css => all(css).length));
  // The chosen microphone, then one pending bubble that leaves with the box.
  one('[data-next-mic]').click(); await s.settle();
  note('microphone', s.microphones.at(-1));
  one('[data-next-voice-send]').click(); await s.settle();
  note('pending voice', [all('[data-next-voice-pending]').length, all('.voice-host').length]);
  await route.unsentVoice?.();
  await route.leave(); await route.open(); await s.settle();
  note('voice after Back', all('[data-next-voice-pending]').length);
  const before = s.writes.length, uploads = s.uploads.length;
  type('unsent words'); await s.settle();
  await route.leave(); await route.open(); await s.settle();
  note('draft after Back', one('[data-next-message]').value);
  // Send with the upload held, then try again twice.
  const picker = one('[data-next-file-input]');
  Object.defineProperty(picker, 'files', { configurable: true, value: [new s.window.File(['test'], 'picture.png', { type: 'image/png' })] });
  picker.dispatchEvent(new s.window.Event('change'));
  await eventually(() => all('.next-composer-attachment').length);
  s.wire.heldUpload = [];
  one('[data-next-send]').click(); await eventually(() => s.wire.heldUpload.length);
  one('[data-next-send]').click(); one('[data-next-message]').dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await s.settle();
  note('held', [one('[data-next-message]').value, sent(before), s.uploads.length - uploads]);
  s.wire.heldUpload.shift()(); s.wire.heldUpload = null;
  await eventually(() => s.writes.length > before); await s.settle();
  note('sent once', [sent(before), one('[data-next-message]').value, all('.next-composer-attachment').length]);
  await route.sent?.();
  type('the next one'); await s.settle();
  await route.leave(); await route.open(); await s.settle();
  note('next draft after Back', one('[data-next-message]').value);
  one('[data-next-send]').click(); await eventually(() => s.writes.length > before + 1); await s.settle();
  note('second message', [sent(before + 1), one('[data-next-message]').value]);
  await route.sent?.(); await route.leave(); await s.settle();
  return trace;
}

test('Home, an agent, saved, registered and new threads share one mounted composer journey', async t => {
  const s = await composerShell(t); await s.settle();
  const expected = [
    ['one box, microphone and voice host', [1, 1, 1]],
    ['microphone', 'desk-mic'],
    ['pending voice', [1, 1]],
    ['voice after Back', 0],
    ['draft after Back', 'unsent words'],
    ['held', ['unsent words', [], 1]],
    ['sent once', [[[true, 'unsent words', 1]], '', 0]],
    ['next draft after Back', 'the next one'],
    ['second message', [[[true, 'the next one', 0]], '']],
  ];
  for (const [name, route] of Object.entries(s.routes)) assert.deepEqual(await writeThrough(s, route), expected, name);
  assert.equal(s.writes.length, 14);
});

test('a changed or unverified thread agent sends nothing and keeps the draft in every registered composer', async t => {
  const s = await composerShell(t); await s.settle();
  const next = { stream_id: 'fixture:c', generation: 'generation-c' };
  const refusals = {
    'The thread’s agent changed.': shown => ({ ...shown, chat: next, lead: next }),
    'Couldn’t verify the thread’s agent. Your draft is saved.': () => { throw new Error('Thread unavailable'); },
  };
  for (const name of ['registered thread', 'created thread', 'registered thread from Home']) {
    const route = s.routes[name], pane = () => s.$(route.pane), box = () => pane().querySelector('[data-next-message]');
    await route.open(); await s.settle();
    box().value = 'for this agent only'; box().dispatchEvent(new s.window.Event('input', { bubbles: true }));
    for (const [sentence, show] of Object.entries(refusals)) {
      s.wire.show = show; pane().querySelector('[data-next-send]').click(); await s.settle(4); s.wire.show = null;
      assert.equal(pane().querySelector('.next-composer-error:not([hidden])')?.textContent, sentence, name);
      assert.equal(box().value, 'for this agent only', name); assert.equal(s.writes.length, 0, name);
    }
    await route.leave(); await route.open(); await s.settle();
    assert.equal(box().value, 'for this agent only', name + ' after Back');
    pane().querySelector('[data-next-send]').click(); await s.settle();
    assert.deepEqual(s.writes.splice(0), [[route.to, 'for this agent only', 0]], name);
    await route.sent?.(); await route.leave();
  }
});

test('an exact earlier source is read-only and leaves the only composer outside it', async t => {
  const { shell } = await openEarlierHome(t);
  const source = shell.$('.assistant-earlier-history');
  assert.equal(source.querySelector('[data-next-composer],[data-next-message],[data-next-mic],[data-next-send],textarea,.voice-host,.thread-recovery'), null);
  assert.equal(shell.window.document.querySelectorAll('[data-pane=assistant] [data-next-message]').length, 1);
});

// ---- F3: a lanes line counts as shown only while the seat is open with Lanes as its face (ReadableLanes.tsx `active`)
async function openFeedShell(t) {
  const REV = 'a'.repeat(64);
  const line = id => ({ seq: Number(id.replace(/\D/g, '')), update_id: id, lane_id: 'wl-shell', lane_title: 'Shell lane', goal_id: null, goal_title: null,
    spec_id: null, until: null, kind: 'item_done', text: `Line ${id}`, ts: '2026-12-15T05:50:00Z', seen_mark: null });
  const work_lanes = { type: 'work_lanes.inventory', counts: { open: 1 }, latest_update: line('u-1'), updates_new: 2,
    lanes: [{ lane_id: 'wl-shell', title: 'Shell lane', state: 'active', activity: 'working', progress_at: '2026-12-15T05:50:00Z', detail_revision: REV,
      goal_road: '', goal_classes: '', goal_counts: [0, 0, 0, 0], goals_total: 0, members: [], members_total: 0, latest_update: line('u-2'), updates_new: 1, goals: [] }] };
  const marks = [];
  const s = openShell(t, 1440, null, false, window => {
    // Reduced motion: a pushed screen is in place at once, so the card shows one screen at a time.
    window.matchMedia = query => ({ matches: /reduce/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
    Object.assign(window.cc, {
      getChatStreamState: async () => ({ connected: true, state_version: 1, capabilities: { work_lane_updates_v1: true },
        sessions: window.PentacleChatStore.getState().sessions, work_lanes }),
      workLanesUpdates: async () => ({ type: 'work_lanes.updates.ok', rows: [], next: null, new_total: 0, head: 2 }),
      workLanesUpdatesSeen: async request => { marks.push(request); return { type: 'work_lanes.updates.seen.ok', mark: 1 }; },
      workLanesShow: async () => ({ type: 'work_lanes.show.ok', lane: { lane_id: 'wl-shell' }, members: [], members_total: 0, members_next: null,
        detail_revision: REV, projection: { lane_id: 'wl-shell', goals: [], goals_total: 0, members: [], members_total: 0, members_next: null } }),
    });
  });
  await flush(); await flush();
  const shown = selector => { const node = s.$(selector); return !!node && !node.hidden && !node.closest('[hidden]'); };
  const label = name => s.$(`button[aria-label^="${name}"]`);
  const lineMarks = () => marks.filter(mark => mark.update_ids).map(mark => mark.update_ids);
  const laneLink = () => {
    const link = s.window.document.createElement('a');
    link.className = 'next-lane-name-link'; link.dataset.laneId = 'wl-shell'; link.textContent = 'Shell lane';
    s.$('.pane .thread-inner').append(link);
    link.click();
  };
  if (shown('.lanes-card')) label('Atlas').click();
  await flush();
  return { s, shown, label, marks, lineMarks, laneLink };
}

test('F3: a hidden or covered Lanes face marks nothing; hiding it by the rail or by Questions leaves its top screen once', async t => {
  const { s, shown, label, lineMarks } = await openFeedShell(t);
  const before = lineMarks().length;
  label('Atlas').click();
  await flush();
  assert.equal(shown('.lanes-face'), true);
  assert.ok(s.$('.lanes-face [data-testid="updates-tile-all"]'), 'home shows its tile line');
  label('Questions').click();
  await flush();
  assert.deepEqual(lineMarks().slice(before), [['u-1']], 'Questions taking the seat leaves home once');
  s.window.dispatchEvent(new s.window.Event('resize'));
  label('Atlas').click();
  await flush();
  assert.deepEqual(lineMarks().slice(before), [['u-1']], 'coming back marks nothing');
  label('Atlas').click();
  await flush();
  assert.equal(shown('.lanes-card'), false);
  assert.deepEqual(lineMarks().slice(before), [['u-1'], ['u-1']], 'the rail hiding the seat leaves home once more, for the home it showed again');
  label('Questions').click();
  label('Questions').click();
  await flush();
  assert.equal(lineMarks().length - before, 2, 'opening and closing the seat on Questions marks no lanes line');
});

test('F3: a transcript lane link that opens the hidden card marks no home line it never showed', async t => {
  const { s, shown, label, lineMarks, laneLink } = await openFeedShell(t);
  const before = lineMarks().length;
  laneLink();
  await flush(); await flush();
  assert.equal(shown('.lanes-face'), true);
  assert.ok(s.$('.lanes-face [data-lanes-action="back"]'), 'the card opened on the lane, above home');
  assert.deepEqual(lineMarks().slice(before), [], 'home was never on screen');
  for (let i = 0; i < 40 && !s.$('.lanes-face [data-testid="updates-tile-wl-shell"]'); i++) await flush();
  assert.ok(s.$('.lanes-face [data-testid="updates-tile-wl-shell"]'), 'the lane page is drawn with its own tile line');
  label('Atlas').click();
  await flush();
  assert.equal(shown('.lanes-card'), false);
  assert.deepEqual(lineMarks().slice(before), [['u-2']], 'hiding the card sends the lane line it showed, never the home line');
});

// ---- Lane slices: the shell tells the lane reads when the connection drops, so the reconnect snapshot reads slices again.
test('slices: after a disconnect and the reconnect snapshot the lane page reads its slices again and keeps its layout meanwhile', async t => {
  const REV = 'a'.repeat(64), shows = [], held = [];
  const goal = { goal_id: 'g-fern', title: 'Fern goal', rank: 1, pos: 0, state: 'in_progress', done: 0, total: 2, moving: 1, blocked: 0, working: false };
  const work_lanes = { type: 'work_lanes.inventory', counts: { open: 1 }, lanes: [{ lane_id: 'wl-shell', title: 'Shell lane', state: 'active', activity: 'working',
    progress_at: '2026-12-15T05:50:00Z', detail_revision: REV, version: 1, goal_road: 'm', goal_classes: 'm-', goal_counts: [1, 0, 0, 0], goals_total: 1, goals: [goal], members: [], members_total: 0 }] };
  const detail = { type: 'work_lanes.show.ok', lane: { lane_id: 'wl-shell', version: 1, members: [] }, members: [], members_total: 0, members_next: null,
    detail_revision: REV, projection: { lane_id: 'wl-shell', goals: [goal], goals_total: 1, members: [], members_total: 0, members_next: null } };
  const sliced = name => ({ ...detail, slices: [{ lane_id: 'wl-shell', slice_id: 'sl-ferns', name }], slice_links: { 'g-fern': 'sl-ferns' } });
  let hold = false;
  const s = openShell(t, 1440, null, false, window => {
    window.matchMedia = query => ({ matches: /reduce/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
    Object.assign(window.cc, {
      getChatStreamState: async () => ({ connected: true, state_version: 1, sessions: window.PentacleChatStore.getState().sessions, work_lanes }),
      workLanesShow: async (_laneId, options = {}) => {
        shows.push(options);
        if (!options.withSlices) return detail;
        return hold ? new Promise(resolve => held.push(resolve)) : sliced('Ferns');
      },
    });
  });
  await flush(); await flush();
  const link = s.window.document.createElement('a');
  link.className = 'next-lane-name-link'; link.dataset.laneId = 'wl-shell'; link.textContent = 'Shell lane';
  s.$('.pane .thread-inner').append(link);
  link.click();
  for (let i = 0; i < 6; i++) await flush();
  const heading = () => s.$('[data-testid="next-lanes-slice-head-sl-ferns"]');
  const sliceReads = () => shows.filter(options => options.withSlices).length;
  assert.ok(heading(), 'the lane page draws its slice heading');
  assert.equal(sliceReads(), 1);
  hold = true;
  s.frame({ connected: false, state_version: 2 });
  await flush();
  assert.equal(sliceReads(), 1, 'nothing is read while disconnected');
  s.frame({ type: 'snapshot', connected: true, state_version: 3, work_lanes });
  for (let i = 0; i < 6; i++) await flush();
  assert.equal(sliceReads(), 2, 'the reconnect snapshot reads the slices again at the same pair');
  assert.ok(heading(), 'the page keeps its layout while the read is out');
  held[0](sliced('Ferns and moss'));
  for (let i = 0; i < 6; i++) await flush();
  assert.equal(heading()?.getAttribute('aria-label'), 'Ferns and moss, 1 goal, 1 in progress', 'the new answer replaces it');
});

// R0: the browser's own socket to the host can drop with no connected:false frame; the slices must still be read again.
async function slicesTransportShell(t) {
  const REV = 'a'.repeat(64), shows = [], held = [];
  const goal = { goal_id: 'g-fern', title: 'Fern goal', rank: 1, pos: 0, state: 'in_progress', done: 0, total: 2, moving: 1, blocked: 0, working: false };
  const work_lanes = { type: 'work_lanes.inventory', counts: { open: 1 }, lanes: [{ lane_id: 'wl-shell', title: 'Shell lane', state: 'active', activity: 'working',
    progress_at: '2026-12-15T05:50:00Z', detail_revision: REV, version: 1, goal_road: 'm', goal_classes: 'm-', goal_counts: [1, 0, 0, 0], goals_total: 1, goals: [goal], members: [], members_total: 0 }] };
  const detail = { type: 'work_lanes.show.ok', lane: { lane_id: 'wl-shell', version: 1, members: [] }, members: [], members_total: 0, members_next: null,
    detail_revision: REV, projection: { lane_id: 'wl-shell', goals: [goal], goals_total: 1, members: [], members_total: 0, members_next: null } };
  const world = { links: { 'g-fern': 'sl-ferns' }, hold: false, open: true, epoch: 1, disconnect: null, reconnect: null };
  const answer = () => ({ ...detail, slices: [{ lane_id: 'wl-shell', slice_id: 'sl-ferns', name: 'Ferns' }], slice_links: { ...world.links } });
  const s = openShell(t, 1440, null, false, window => {
    window.matchMedia = query => ({ matches: /reduce/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
    Object.assign(window.cc, {
      webConnectionState: () => ({ open: world.open, epoch: world.epoch }),
      onDisconnect(fn) { world.disconnect = fn; },
      onReconnect(fn) { world.reconnect = fn; },
      getChatStreamState: async () => ({ connected: true, state_version: 1, sessions: window.PentacleChatStore.getState().sessions, work_lanes }),
      workLanesShow: async (_laneId, options = {}) => {
        shows.push(options);
        if (!options.withSlices) return detail;
        return world.hold ? new Promise((resolve, reject) => held.push({ resolve, reject })) : answer();
      },
    });
  });
  await flush(); await flush();
  const link = s.window.document.createElement('a');
  link.className = 'next-lane-name-link'; link.dataset.laneId = 'wl-shell'; link.textContent = 'Shell lane';
  s.$('.pane .thread-inner').append(link);
  return {
    s, world, held, answer,
    open: async () => { link.click(); for (let i = 0; i < 6; i++) await flush(); },
    heading: () => s.$('[data-testid="next-lanes-slice-head-sl-ferns"]'),
    loose: () => s.$('[data-testid="next-lanes-lane-group-moving"] [data-goal-id="g-fern"]'),
    sliceReads: () => shows.filter(options => options.withSlices).length,
    lose: async () => { world.open = false; world.disconnect({ epoch: world.epoch }); await flush(); },
    regain: async () => { world.epoch += 1; world.open = true; world.reconnect({ epoch: world.epoch }); for (let i = 0; i < 8; i++) await flush(); },
  };
}

test('R0 slices: after the browser socket drops and comes back at the same pair, a link removed meanwhile is read again', async t => {
  const shell = await slicesTransportShell(t);
  await shell.open();
  assert.ok(shell.heading(), 'the goal is under its slice');
  assert.equal(shell.sliceReads(), 1);
  await shell.lose();
  shell.world.links = {}; // the goal left the lane and came back while the browser was away: its link is gone, the pair is the same
  await shell.regain();
  assert.equal(shell.sliceReads(), 2, 'the slices are read again after the socket comes back');
  assert.equal(shell.heading(), null, 'the removed link is not drawn');
  assert.ok(shell.loose(), 'the goal is drawn in no slice');
});

test('R0 slices: a slices read in flight when the browser socket drops is read again after it comes back', async t => {
  const shell = await slicesTransportShell(t);
  shell.world.hold = true;
  await shell.open();
  assert.equal(shell.sliceReads(), 1);
  await shell.lose();
  shell.held[0].reject(new Error('pentacle web host connection lost'));
  for (let i = 0; i < 4; i++) await flush();
  shell.world.hold = false;
  await shell.regain();
  assert.equal(shell.sliceReads(), 2, 'the read lost with the socket does not stay failed');
  assert.ok(shell.heading(), 'the reconnect answer draws the heading');
});

// Typed links to catalog boards. The catalog loader is replaced so no script loads; boards are made up.
function catalogLinkShell(t, { items = [], thread = null } = {}) {
  // Every shell in this file shares the page modules; each starts with no catalog boards.
  entryRequire('./chat').setDashboardBoards([]);
  const loaderModule = entryRequire('../dashboards/catalog_loader.js');
  const real = loaderModule.createLoader;
  const mounts = [], unmounts = [];
  let answer = null, catalog = null;
  // A removed catalog answers as the loader does when the host has no catalog asset.
  const ready = () => catalog ? { status: 'ready', catalog } : { status: 'unavailable', catalog: null };
  loaderModule.createLoader = () => ({
    refresh: () => answer ? answer.promise : Promise.resolve(ready()),
    merge: result => ({ errors: [], boards: (result.catalog?.boards || []).filter(board => board.kind === 'web-adapter').map(board => ({
      ...board,
      mount: (container, ctx) => { mounts.push([board.id, ctx]); container.textContent = board.id; container.dataset.boardState = 'ready'; return { id: board.id }; },
      unmount: refs => unmounts.push(refs.id),
    })) }),
  });
  t.after(() => { loaderModule.createLoader = real; });
  const web = { script: 'web/fixture.js', sha256: 'c'.repeat(64) };
  const boards = {
    adapter: { id: 'fixture-adapter', name: 'Fixture Adapter', kind: 'web-adapter', web },
    other: { id: 'fixture-other', name: 'Fixture Other', kind: 'web-adapter', web, actions: ['assetList'] },
    household: { id: 'fixture-household', name: 'Fixture Household', kind: 'web-adapter', web, actions: ['household'] },
  };
  const hold = () => { let resolve; answer = { promise: new Promise(r => { resolve = r; }) }; answer.resolve = () => { const a = answer; answer = null; resolve(ready()); return a.promise; }; };
  hold();
  const s = openShell(t, 1440, null, false, window => {
    useRealChatView(window);
    Object.assign(window.PentacleChatCore, require('../pentacle-chat-core/src/services/dashboardLinks.ts'));
    window.__PENTACLE_CONFIG__ = { dashboards: { catalogSpecId: 'fixture__dashboard_catalog' } };
    const detail = window.PentacleChatStore.selectSessionDetail;
    window.PentacleChatStore.selectSessionDetail = id => id === 'fixture:assistant' ? { transcriptItems: items } : detail(id);
    thread?.(window);
  });
  return { ...s, mounts, unmounts, boards,
    // The first answer is the page's own load read; later changes arrive only as the catalog asset's frames,
    // never through the Dashboards menu. `null` removes the catalog.
    async publish(next) {
      catalog = next && { boards: next };
      if (answer) await answer.resolve();
      else s.frame({ type: next ? 'asset.update' : 'asset.removed', asset_id: 'dashboard-catalog', spec_id: 'fixture__dashboard_catalog' });
      for (let i = 0; i < 5; i++) await flush();
      assert.equal(s.window.document.querySelector('.dashboard-choice'), null, 'the Dashboards menu was never opened');
    },
    // A change the page hears no frame for, as while the Web host is away.
    away(next) { catalog = next && { boards: next }; },
    links: () => [...s.window.document.querySelectorAll('[data-pane=assistant] [data-next-dashboard-link]')],
    pressed: () => [...s.window.document.querySelectorAll('[data-pane=assistant] [data-next-dashboard-link][aria-pressed=true]')].map(link => link.dataset.nextDashboardLink) };
}

const linkItem = (id, text, dashboardLink) => ({ id, messageId: id, kind: 'ASSIST', tone: 'assistant', label: '', text,
  displayRule: 'bubble:assistant', eventCase: '', provider: '', source: '', timestamp: '2026-12-20T00:00:00Z', timestampLabel: '',
  isUser: false, attachments: [], dashboardLink });

test('catalog board links in the chat draw once the catalog arrives and follow, outline, close, replace and retarget', async t => {
  const items = [
    linkItem('l1', 'Dashboard: fixture-adapter', { dashboard: 'fixture-adapter' }),
    linkItem('l2', 'Shelf a', { dashboard: 'fixture-adapter', target: { path: ['a'] }, title: 'Shelf a' }),
    linkItem('l3', 'Shelf b', { dashboard: 'fixture-adapter', target: { path: ['b', 'c'] } }),
    linkItem('l4', 'Dashboard: fixture-other', { dashboard: 'fixture-other' }),
    linkItem('l5', 'Not openable here', { dashboard: 'fixture-household' }),
  ];
  const s = catalogLinkShell(t, { items });
  await flush();
  assert.equal(s.links().length, 0, 'no card before the catalog arrives');
  assert.match(s.$('[data-pane=assistant]').textContent, /Dashboard: fixture-adapter/);
  await s.publish([s.boards.adapter, s.boards.other, s.boards.household]);
  assert.deepEqual(s.links().map(link => link.dataset.nextDashboardLink),
    ['adapter:fixture-adapter', 'adapter:fixture-adapter/a', 'adapter:fixture-adapter/b/c', 'adapter:fixture-other']);
  const [home, shelfA, shelfB, other] = s.links();
  shelfA.click();
  assert.equal(s.$('.hosted-dashboard').hidden, false);
  assert.equal(JSON.stringify(s.mounts.map(([id, ctx]) => [id, ctx.target, ctx.mode])), JSON.stringify([['fixture-adapter', ['a'], 'interactive']]));
  assert.deepEqual(s.pressed(), ['adapter:fixture-adapter/a']);
  s.links()[2].click();
  assert.equal(JSON.stringify([s.mounts.at(-1)[0], s.mounts.at(-1)[1].target]), JSON.stringify(['fixture-adapter', ['b', 'c']]));
  assert.deepEqual(s.unmounts, ['fixture-adapter']);
  assert.deepEqual(s.pressed(), ['adapter:fixture-adapter/b/c']);
  s.links()[0].click();
  assert.equal(JSON.stringify(s.mounts.at(-1)[1].target), '[]', 'a link with no target opens the board at home');
  assert.deepEqual(s.pressed(), ['adapter:fixture-adapter']);
  s.links()[3].click();
  assert.equal(s.mounts.at(-1)[0], 'fixture-other', 'another dashboard replaces what the card shows');
  assert.deepEqual(s.pressed(), ['adapter:fixture-other']);
  s.links()[3].click();
  assert.equal(s.$('.hosted-dashboard').hidden, true, 'a second click closes it');
  assert.deepEqual(s.pressed(), []);
  assert.equal(s.mounts.length, 4);
  assert.ok(home && shelfB && other);
  s.links()[1].click();
  await s.publish([s.boards.other]);
  assert.deepEqual(s.links().map(link => link.dataset.nextDashboardLink), ['adapter:fixture-other'],
    'a board that leaves the catalog turns back into ordinary messages');
  assert.equal(s.$('.hosted-dashboard').hidden, true, 'and its open card closes');
  assert.match(s.$('[data-pane=assistant]').textContent, /Shelf a/);
  await s.publish([{ ...s.boards.adapter, name: 'Fixture Renamed' }, s.boards.other]);
  assert.equal(s.links().length, 4, 'a board that comes back draws its cards again');
  assert.match(s.links()[0].textContent, /Fixture Renamed/, 'with the name the catalog now gives it');
  await s.publish(null);
  assert.equal(s.links().length, 0, 'a removed catalog turns every link back into an ordinary message');
  assert.match(s.$('[data-pane=assistant]').textContent, /Dashboard: fixture-other/);
});

test('links follow the catalog at once while a removed board that is in use stays open', async t => {
  const s = catalogLinkShell(t, { items: [linkItem('l1', 'Shelf a', { dashboard: 'fixture-adapter', target: { path: ['a'] } })] });
  await s.publish([s.boards.adapter]);
  s.links()[0].click();
  s.$('.hosted-body').dispatchEvent(new s.window.Event('pointerdown', { bubbles: true }));
  await s.publish([s.boards.other]);
  assert.equal(s.links().length, 0);
  assert.equal(s.$('.hosted-dashboard').hidden, false);
  assert.deepEqual(s.unmounts, []);
  await s.publish([s.boards.adapter, s.boards.other]);
  assert.deepEqual(s.pressed(), ['adapter:fixture-adapter/a'], 'the board that came back is the one still open');
  assert.equal(s.mounts.length, 1);
});

test('a Web host reconnect reads the catalog again, though no frame comes with it', async t => {
  let reconnect;
  const s = catalogLinkShell(t, { items: [linkItem('l1', 'Dashboard: fixture-adapter', { dashboard: 'fixture-adapter' })],
    thread: window => { window.cc.onReconnect = fn => { reconnect = fn; }; } });
  await s.publish([s.boards.adapter]);
  assert.equal(s.links().length, 1);
  s.away([]);
  reconnect({ epoch: 2 });
  for (let i = 0; i < 5; i++) await flush();
  assert.equal(s.links().length, 0, 'a board that left the catalog while the host was away is an ordinary message');
  s.away([{ ...s.boards.adapter, name: 'Fixture Renamed' }]);
  reconnect({ epoch: 3 });
  for (let i = 0; i < 5; i++) await flush();
  assert.match(s.links()[0]?.textContent || '', /Fixture Renamed/, 'and one that came back draws with its new name');
  assert.equal(s.window.document.querySelector('.dashboard-choice'), null, 'the Dashboards menu was never opened');
});

test('at phone width a catalog link opens its board full screen and closing returns to the chat', async t => {
  const s = catalogLinkShell(t, { items: [linkItem('l1', 'Dashboard: fixture-adapter', { dashboard: 'fixture-adapter' })] });
  s.window.innerWidth = 390;
  s.window.dispatchEvent(new s.window.Event('resize'));
  await s.publish([s.boards.adapter]);
  s.links()[0].click();
  assert.equal(s.$('.hosted-dashboard').hidden, false);
  assert.equal(s.$('[data-pane=assistant]').closest('[hidden]') !== null || s.$('.assistant')?.hidden !== false, true);
  s.$('.hosted-dashboard [aria-label="Close dashboard"]').click();
  assert.equal(s.$('.hosted-dashboard').hidden, true);
  assert.equal(s.links().length, 1);
});

test('a catalog board link in a thread card draws once the catalog arrives and opens the board with its target', async t => {
  const wire = threadWire, id = wire.show.thread_id;
  const row = { ...wire.timeline.entries[0], text: 'Shelf a', opening_words: 'Shelf a',
    dashboard_link: { dashboard: 'fixture-adapter', target: { path: ['a'] }, title: 'Shelf a' } };
  const s = catalogLinkShell(t, { thread: window => {
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    window.history.replaceState(null, '', '/next/?thread=' + id);
    window.PentacleChatStore.getState().sessions[0].capabilities = { protected_home_v1: true };
    Object.assign(window.cc, {
      async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: '1' }; },
      async threadHomeResolve() { throw new Error('thread_not_found'); },
      async threadList(scope, view) { return { ...wire.list, view, threads: [] }; },
      async threadShow() { return { ...wire.show, state: 'finished' }; },
      async threadTimeline(_scope, _id, after) {
        const rows = after ? [] : [row], last = rows.at(-1);
        return { ...wire.timeline, entries: rows, next_key: last ? [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] : null };
      },
    });
  } });
  await eventually(() => s.$('.thread-card .slot-chat-assistant-card'));
  assert.equal(s.$('.thread-card [data-next-dashboard-link]'), null, 'an ordinary message before the catalog arrives');
  assert.match(s.$('.thread-card').textContent, /Shelf a/);
  await s.publish([s.boards.adapter]);
  const link = await eventually(() => s.$('.thread-card [data-next-dashboard-link]'));
  assert.equal(link.dataset.nextDashboardLink, 'adapter:fixture-adapter/a');
  link.click();
  assert.equal(s.$('.hosted-dashboard').hidden, false);
  assert.equal(JSON.stringify(s.mounts.map(([board, ctx]) => [board, ctx.target])), JSON.stringify([['fixture-adapter', ['a']]]));
  assert.equal(s.$('.thread-card [data-next-dashboard-link]').getAttribute('aria-pressed'), 'true');
  await s.publish([{ ...s.boards.adapter, name: 'Fixture Renamed' }]);
  const renamed = await eventually(() => /Fixture Renamed/.test(s.$('.thread-card [data-next-dashboard-link]')?.textContent || '')
    && s.$('.thread-card [data-next-dashboard-link]'));
  assert.equal(renamed.getAttribute('aria-pressed'), 'true', 'the repainted card keeps the open link pressed');
  assert.equal(s.$('.hosted-dashboard').hidden, false);
  await s.publish(null);
  await eventually(() => !s.$('.thread-card [data-next-dashboard-link]'));
  assert.match(s.$('.thread-card').textContent, /Shelf a/, 'a removed catalog leaves the ordinary message');
  assert.equal(s.$('.hosted-dashboard').hidden, true);
});

// The earlier-history dialog over these rows, opened the way a reader opens it: a thread link to a message
// whose home is earlier than the loaded chat. `ready` runs after the shell starts and before the dialog opens.
const earlierRow = (message, text, dashboardLink, attachments) => ({ subject_kind: 'publication', entry_kind: 'publication',
  subject_stream: 'fixture:assistant', subject_id: message, author: 'fixture:desk', happened_at: '2026-12-21T08:00:00Z',
  written_at: '2026-12-21T08:00:00Z', opening_words: text, pointer: { publication_key: message }, detail: '', source_missing: false,
  full_text: true, text, dashboard_link: dashboardLink, ...(attachments && { attachments }) });
async function earlierHistoryDialog(t, rows, ready = async () => {}, items = []) {
  const stream = 'fixture:assistant', source = 'thr-earlier', message = rows[0].subject_id;
  const key = row => [row.happened_at, row.subject_id, row.subject_kind, row.subject_stream];
  // The page opens at the linked row, and its next key is its last row's, as the core decoder requires.
  const anchor = key(rows[0]), nextKey = key(rows.at(-1));
  const resolutions = [], fetches = [];
  let finish;
  const resolution = new Promise(resolve => { finish = resolve; });
  const s = catalogLinkShell(t, { items, thread: window => {
    window.history.replaceState(null, '', `/next/?thread=${source}&message=${message}`);
    window.PentacleChatStore.getState().sessions[0].capabilities = { protected_home_v1: true, shared_home_history_v1: true };
    window.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
    window.HTMLDialogElement.prototype.close = function () { this.open = false; this.dispatchEvent(new window.Event('close')); };
    window.HTMLImageElement.prototype.decode = async () => {};
    Object.assign(window.cc, {
      async threadScopeGet() { return { namespace: 'a'.repeat(64), connectionGeneration: 1 }; },
      threadHomeResolve: (...args) => { resolutions.push(args); return resolution; },
      async threadHomeHistory() {
        return { type: 'thread_ledger.assistant.home.history.ok', stream_id: stream, source_thread_id: source, entries: rows, next_key: nextKey };
      },
      async chatFetchBlob(key) { fetches.push(key); return { ok: true, content_b64: 'YWJj' }; },
    });
  } });
  await ready(s);
  for (let turn = 0; turn < 20 && resolutions.length === 0; turn++) await flush();
  const scroll = reader(s, s.$('[data-pane=assistant] .thread'));
  scroll(1600);
  scroll(240);
  finish({ type: 'thread_ledger.assistant.home.resolve.ok', stream_id: stream, source_thread_id: source,
    message_id: message, earlier_history: true, ledger_anchor: anchor });
  await eventually(() => s.$('.assistant-earlier-history [data-transcript-key]'));
  for (let i = 0; i < 5; i++) await flush();
  return { s, fetches, dialog: () => s.$('.assistant-earlier-history') };
}

test('a catalog board link in the earlier-history dialog opens the board and closes the dialog', async t => {
  const { s, dialog } = await earlierHistoryDialog(t,
    [earlierRow('earlier-link', 'Dashboard: fixture-adapter', { dashboard: 'fixture-adapter', target: { path: ['b'] } })],
    s => s.publish([s.boards.adapter]));
  const link = await eventually(() => s.$('.assistant-earlier-history [data-next-dashboard-link]'));
  assert.equal(link.dataset.nextDashboardLink, 'adapter:fixture-adapter/b');
  link.click();
  await eventually(() => s.mounts.length === 1);
  assert.equal(JSON.stringify(s.mounts[0][1].target), JSON.stringify(['b']));
  assert.equal(s.$('.hosted-dashboard').hidden, false);
  assert.equal(dialog(), null, 'the dialog closes');
});

test('earlier-history links draw, change and leave with the catalog, and the open one is pressed', async t => {
  const { s, dialog } = await earlierHistoryDialog(t, [
    earlierRow('earlier-home', 'Dashboard: fixture-adapter', { dashboard: 'fixture-adapter' }),
    earlierRow('earlier-shelf', 'Shelf b', { dashboard: 'fixture-adapter', target: { path: ['b'] } }),
  ], async s => {
    await s.publish([s.boards.adapter]);
    // The board is already open, at home, before the dialog paints: a link in the chat opened it.
    s.links()[0].click();
    await eventually(() => s.mounts.length === 1);
  }, [linkItem('chat-home', 'Dashboard: fixture-adapter', { dashboard: 'fixture-adapter' })]);
  // The dialog paints oldest first, so the linked row (the page's newest) is last.
  const marks = () => [...dialog().querySelectorAll('[data-next-dashboard-link]')]
    .map(link => [link.dataset.nextDashboardLink, link.getAttribute('aria-pressed')]);
  assert.equal(JSON.stringify(marks()), JSON.stringify([['adapter:fixture-adapter/b', 'false'], ['adapter:fixture-adapter', 'true']]),
    'a newly painted link to the open target starts pressed; another target does not');
  await s.publish([{ ...s.boards.adapter, name: 'Fixture Renamed' }]);
  await eventually(() => /Fixture Renamed/.test(dialog().textContent));
  assert.equal(JSON.stringify(marks()), JSON.stringify([['adapter:fixture-adapter/b', 'false'], ['adapter:fixture-adapter', 'true']]),
    'a repaint after a catalog change keeps the marks');
  s.$('.hosted-dashboard [aria-label="Close dashboard"]').click();
  assert.equal(JSON.stringify(marks().map(([, pressed]) => pressed)), '["false","false"]', 'closing the board unpresses the open dialog');
  await s.publish(null);
  await eventually(() => !dialog().querySelector('[data-next-dashboard-link]'));
  assert.match(dialog().textContent, /Shelf b/, 'a removed catalog leaves ordinary messages');
});

for (const when of ['before the catalog arrives', 'after the board leaves the catalog']) {
  test('a pictured earlier-history link is an ordinary picture that loads and opens ' + when, async t => {
    const png = { key: 'e'.repeat(64), mime: 'image/png', bytes: 67 };
    const { s, fetches, dialog } = await earlierHistoryDialog(t,
      [earlierRow('earlier-picture', 'With picture', { dashboard: 'fixture-adapter', target: { path: ['a'] } }, [png])],
      async s => { if (when.startsWith('after')) await s.publish([s.boards.adapter]); });
    if (when.startsWith('after')) {
      assert.ok(dialog().querySelector('[data-next-dashboard-link] img'), 'the card while the board is in the catalog');
      await s.publish([]);
      await eventually(() => !dialog().querySelector('[data-next-dashboard-link]'));
    }
    const thumbnail = await eventually(() => dialog().querySelector('.slot-chat-media-button[data-viewer-src]'));
    assert.equal(thumbnail.querySelector('img').getAttribute('src'), 'data:image/png;base64,YWJj');
    assert.ok(fetches.includes(png.key));
    assert.equal(thumbnail.querySelector('.slot-chat-media-loading'), null, 'no lasting Loading image');
    thumbnail.click();
    await eventually(() => s.$('.picture-card:not([hidden]) .picture-image[src]'));
    assert.equal(dialog(), null, 'the dialog closes and the picture opens beside the chat');
  });
}

test('the bound Chat draws a saved decision after its source message and opens to his words', async t => {
  const s = filingShell(t, true);
  const said = { id: 'said', kind: 'USER', isUser: true, tone: 'user', displayRule: 'bubble:user',
    text: 'Use one shared tempo for the whole set.', messageId: 'send-7', daemonSeq: 7 };
  const select = s.window.PentacleChatStore.selectSessionDetail;
  s.window.PentacleChatStore.selectSessionDetail = (stream, ...args) => stream === binding.stream_id
    ? { streamId: stream, transcriptItems: [said] } : select(stream, ...args);
  const decision = { kind: 'decision', sequence: 4, saved_at: '2026-12-23T12:00:00Z', choice: 'One shared tempo', active: true,
    source: { happened_at: '2026-12-23T11:59:00Z', subject_kind: 'operator_message', subject_stream: binding.stream_id, subject_id: 'send-7' } };
  s.window.cc.threadSummary = async (_scope, threadId, requestId) => ({ type: 'thread_ledger.thread.status.ok', thread_id: threadId,
    request_id: requestId, current: { objective: null, checks: [], decisions: [decision], progress: null },
    freshness: { objective_present: false, last_visible_save_at: null, progress_at: null, operator_messages_since_save: null },
    events: [decision], next_before: null });
  await s.select();
  const line = await eventually(() => s.canvas().querySelector('.thread-event-line'));
  assert.equal(line.querySelector('small').textContent, 'Decision');
  assert.equal(line.querySelector('.thread-event-number').textContent, 'P4');
  assert.match(line.previousElementSibling.textContent, /Use one shared tempo for the whole set/);
  assert.equal(line.querySelector('.thread-event-words').textContent, said.text);
  assert.equal(line.getAttribute('data-hue'), 'cyan', "the thread's lane colour reaches the line in the bound Chat");
});

for (const bound of [true, false]) {
  test(`showing earlier messages in ${bound ? 'the bound' : 'an ordinary'} Chat sends no status request`, async t => {
    let summaries = 0, shown = 0;
    const s = bound ? filingShell(t, true) : openShell(t, 1440, null, false, useRealChatView);
    const select = s.window.PentacleChatStore.selectSessionDetail;
    const stream = bound ? binding.stream_id : 'fixture:a';
    const row = { id: 'held', kind: 'USER', isUser: true, tone: 'user', displayRule: 'bubble:user', text: 'A held message.' };
    s.window.PentacleChatStore.selectSessionDetail = (id, options) => {
      if (id !== stream) return select(id, options);
      if (options?.visibleCount > 120) shown++;
      return { streamId: id, transcriptItems: [row], remainingCount: shown ? 0 : 60 };
    };
    const read = s.window.cc.threadSummary;
    s.window.cc.threadSummary = (...args) => { summaries++; return read?.(...args); };
    if (bound) await s.select(); else s.choose('a');
    const older = await eventually(() => s.$('.chat-card:not([hidden]) .next-history-earlier'));
    await flush();
    const before = summaries;
    older.click();
    await eventually(() => shown);
    await flush();
    assert.equal(summaries, before);
  });
}

for (const path of ['live', 'history', 'reconnect', 'incomplete refresh', 'origin timeout', 'socket recovery', 'scoped withdrawal']) {
  test('Home publication label on every mounted paint during ' + path, async t => {
    const bundle = require('esbuild').buildSync({
      entryPoints:[require.resolve('../renderer/src/chat_store_controller.ts')],
      bundle:true, format:'iife', globalName:'storeModule', platform:'node', write:false,
    }).outputFiles[0].text;
    const {ChatStoreController} = new Function('require', bundle + '\nreturn storeModule;')(require);
    const store = new ChatStoreController();
    const client = new (Object.getPrototypeOf(require('../main/chat_stream_client')).constructor)();
    t.after(() => { client.destroy(); store.dispose(); });
    const stream = 'fixture:assistant', id = threadWire.show.thread_id, title = 'Reading plan';
    const session = {stream_id:stream, session_kind:'assistant_composite', session_generation:'one',
      title:'Assistant', visibility:'default', provider:'composite', host:'fixture', session_name:'assistant', online:true};
    const event = {...session, daemon_seq:11, message_id:'publication:11', kind:'ASSIST_TEXT',
      timestamp:'2026-12-23T07:00:00Z', text:'The outline is ready.', publish_kind:'prose',
      raw:{assistant_composite:true, publish_kind:'prose', thread_origin:{direction:'from',thread_id:id,title,color_key:'violet'}}};
    const waiting = Promise.withResolvers(), browse = Promise.withResolvers();
    const requests = [];
    let incomplete = false, epoch = 1, open = true, namespace = 'a'.repeat(64), disconnect, reconnect;
    client._sessions = [session];
    client.connected = true;
    client.requestStreamEventsRaw = async args => {
      requests.push(args);
      return {ok:true, stream_id:stream, session_generation:'one', complete:!incomplete || path === 'origin timeout',
        thread_origins_incomplete:incomplete && path === 'origin timeout',
        events:path === 'live' ? [] : incomplete ? [{...event,raw:{assistant_composite:true}}] : [event]};
    };
    const shell = openShell(t,1080,null,false,window => {
      useRealChatView(window);
      homeGeometry(window);
      window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
      window.PentacleChatStore = store;
      Object.assign(window.cc, {
        getChatStreamState:async()=>({connected:true, sessions:[session], events:[]}),
        onDisconnect: fn => { disconnect = fn; }, onReconnect: fn => { reconnect = fn; },
        webConnectionState: () => ({ open, epoch }),
        threadScopeGet:async()=>open ? {namespace,connectionGeneration:String(epoch)} : null,
        threadList:()=>browse.promise, threadShow:()=>browse.promise,
        async requestStreamEvents(args) {
          const result = await client.requestStreamEvents(args, frame => shell.frame(frame));
          if (path === 'history') await waiting.promise;
          return result;
        },
      });
    });
    const inner = shell.$('[data-pane=assistant] .thread-inner');
    const seen = [];
    function sample() {
      if (!inner.textContent.includes(event.text)) return;
      const edge = inner.querySelector('.assistant-thread-reply');
      const name = edge?.querySelector('[data-assistant-thread-open]')?.title;
      if (!seen.length || seen.at(-1) !== name) seen.push(name);
    }
    const observer = new shell.window.MutationObserver(sample);
    observer.observe(inner, {childList:true, subtree:true, attributes:true});
    t.after(() => observer.disconnect());
    await eventually(()=>requests.length);
    await flush();
    if (path === 'live') client._forwardFrame({type:'chat.event', thread_origins_v1:true, event}, shell.frame);
    waiting.resolve();
    await eventually(()=>inner.textContent.includes(event.text));
    await flush();
    sample();
    if (path === 'reconnect') {
      shell.frame({type:'__reconnect',generation:1,next_generation:2});
      sample();
    }
    if (path === 'live') {
      const count = requests.length;
      shell.frame({type:'assistant.thread_origins.changed',stream_id:stream,refresh_only:true,publication_seq:11});
      await flush();
      assert.equal(requests.length, count, 'a proven live publication needs no repair');
      shell.frame({type:'assistant.thread_origins.changed',stream_id:stream,refresh_only:true,publication_seq:12});
      await eventually(() => requests.length > count);
    }
    if (path === 'socket recovery') {
      open = false; disconnect({epoch, localNamespace:namespace, revoked:false});
      sample();
      const count = requests.length;
      open = true; epoch++; reconnect({epoch});
      await eventually(() => requests.length > count);
      sample();
    }
    if (path === 'incomplete refresh' || path === 'origin timeout') {
      incomplete = true;
      const count = requests.length;
      shell.frame({type:'assistant.thread_origins.changed',stream_id:stream,refresh_only:true});
      await eventually(()=>requests.length > count);
    }
    await flush();
    sample();
    assert.deepEqual(seen,[title]);
    assert.match(inner.querySelector('.assistant-thread-reply').getAttribute('style'), /#b59eff/);
    assert.ok(store.getState().events.every(row => !row.raw?.thread_origin));
    assert.equal(inner.querySelector('[data-assistant-thread-reply]'),null);
    if (path === 'socket recovery') {
      namespace = 'b'.repeat(64);
      shell.frame({type:'pong'});
      await eventually(() => !inner.querySelector('[data-assistant-thread-open]'));
      assert.equal(store.selectSessionDetail(stream).transcriptItems.some(item => item.threadOrigin), false);
    }
    if (path === 'scoped withdrawal') {
      const other = 'thr-' + 'd'.repeat(32);
      for (const [seq, key] of [[12,id],[13,other]]) {
        const publication = {...event,daemon_seq:seq,message_id:'publication:'+seq,text:'Publication '+seq,
          raw:{...event.raw,thread_origin:{...event.raw.thread_origin,thread_id:key,title:key===id?title:'Other plan'}}};
        client._forwardFrame({type:'chat.event', thread_origins_v1:true, event:publication}, shell.frame);
      }
      const links = () => [...inner.querySelectorAll('[data-assistant-thread-open]')].map(node => node.dataset.assistantThreadOpen);
      assert.deepEqual(links(), [id,id,other]);
      incomplete = true;
      shell.frame({type:'assistant.thread_origins.changed',stream_id:stream,affected_seqs:[11]});
      assert.deepEqual(links(), [id,other]);
      await flush();
      shell.frame({type:'assistant.thread_origins.changed',stream_id:stream,affected_thread_id:id});
      assert.deepEqual(links(), [other]);
      await flush();
      assert.deepEqual(links(), [other]);
      shell.frame({type:'assistant.thread_origins.changed',stream_id:stream,affected_seqs:[]});
      assert.deepEqual(links(), []);
    }
  });
}

test('Home publication stays named during refresh and renames once before a real denial', async t => {
  const stream = 'fixture:assistant', id = threadWire.show.thread_id;
  const scope = {namespace:'a'.repeat(64),connectionGeneration:'1'};
  let title = 'Reading plan', origin, allowed = true;
  const answer = {id:'home-post', messageId:'publication:11', daemonSeq:11, kind:'ASSIST_TEXT',
    timestamp:'2026-12-23T07:00:00Z', text:'The outline is ready.', displayRule:'bubble:assistant', tone:'assistant', isUser:false};
  const browse = Promise.withResolvers(), show = Promise.withResolvers();
  const s = openShell(t,1080,null,false,window=>{
    useRealChatView(window);
    homeGeometry(window);
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    Object.assign(window.PentacleChatStore, {
      selectSessionDetail:key=>({transcriptItems:key===stream?[{...answer,threadOrigin:origin}]:[],remainingCount:0}),
      replaceThreadOrigins(key,page) { if (key===stream) origin=page?.[0]?.threadOrigin; },
    });
    Object.assign(window.cc, {
      threadScopeGet:async()=>allowed?scope:null,
      threadList:()=>browse.promise,
      threadShow:()=>show.promise,
      requestStreamEvents:async args=>({ok:true,complete:true,stream_id:args.streamId,received:1,exhausted:true,
        originEvents:allowed?[{threadOrigin:{direction:'from',threadId:id,title}}]:[]}),
    });
  });
  const button = () => s.$('[data-assistant-thread-open]');
  const transitions = [];
  function sample() {
    const current = button()?.title;
    if (!transitions.length || transitions.at(-1)!==current) transitions.push(current);
  }
  await eventually(()=>origin?.title);
  await flush();
  assert.equal(button()?.dataset.assistantThreadOpen,id,'history provides an immediate link before list or show');
  assert.equal(s.$('[data-assistant-thread-reply]'),null);
  sample();
  const observer = new s.window.MutationObserver(sample);
  observer.observe(s.$('[data-pane=assistant] .thread-inner'),{childList:true,subtree:true,attributes:true});
  t.after(()=>observer.disconnect());
  for (let i=0;i<4;i++) {
    s.frame({type:'work_lanes.inventory',lanes:[{lane_id:'lane-a',title:'Lane '+i,state:'active'}]});
    sample();
    await flush();
    sample();
  }
  title = 'Revised reading plan';
  s.frame({type:'assistant.thread_origins.changed',stream_id:stream,refresh_only:true});
  sample();
  await eventually(()=>button()?.title===title);
  sample();
  browse.resolve(threadWire.list);
  show.resolve(threadWire.show);
  await flush(); await flush();
  sample();
  assert.deepEqual(transitions,['Reading plan','Revised reading plan']);
  observer.disconnect();
  allowed = false;
  s.frame({type:'assistant.thread_origins.changed',stream_id:stream});
  assert.equal(button(),null);
  await flush();
  assert.equal(button(),null);
});

// jsdom has no layout. Give the Home scroller and its message rows explicit bounds.
function homeGeometry(window, position = () => 0) {
  const original = window.Element.prototype.getBoundingClientRect;
  window.Element.prototype.getBoundingClientRect = function () {
    if (this.matches('[data-pane=assistant] .thread, [data-pane=assistant] [data-transcript-key]')) {
      const top = this.dataset.transcriptKey ? position(JSON.parse(this.dataset.transcriptKey)[1]) : 0;
      return { top, bottom:top+100, left:0, right:400, width:400, height:100 };
    }
    return original.call(this);
  };
}

test('Home shows read only intersecting posts and follow the scroller without losing bundled names', async t => {
  const stream = 'fixture:assistant', scope = { namespace:'a'.repeat(64), connectionGeneration:'1' };
  const ids = ['a','b','c'].map(letter=>'thr-'+letter.repeat(32));
  const posts = ids.map((threadId,i)=>({ id:'post'+i, messageId:'publication:'+i, daemonSeq:i+1,
    kind:'ASSIST_TEXT', timestamp:'2026-12-23T07:00:00Z', text:'Post '+i, displayRule:'bubble:assistant',
    tone:'assistant', isUser:false, threadOrigin:{direction:'from',threadId,title:'Title '+i} }));
  const row = id=>({ ...threadWire.list.threads[0], thread_id:id, canonical_thread_id:id,
    title:'Title '+ids.indexOf(id), filing:{ ...threadWire.list.threads[0].filing, mark:id } });
  const calls = [];
  let first = 1, linked = false;
  const s = openShell(t,1080,null,false,window=>{
    useRealChatView(window);
    homeGeometry(window, key=>(Number(key.slice(4))-first)*100);
    window.indexedDB = require('./helpers/thread_indexed_db').fakeIndexedDB();
    Object.assign(window.PentacleChatStore,{
      selectSessionDetail:key=>({ transcriptItems:key===stream && linked ? posts : [], remainingCount:0 }),
      replaceThreadOrigins(key,page){ if(key===stream) linked=!!page; },
    });
    Object.assign(window.cc,{
      threadScopeGet:async()=>scope, threadList:async()=>({...threadWire.list,threads:ids.map(row)}),
      threadShow:async(_,id)=>{ calls.push(id); return {...threadWire.show,...row(id),type:'thread_ledger.thread.show.ok'}; },
      requestStreamEvents:async args=>({ok:true,complete:true,stream_id:args.streamId,received:3,exhausted:true,
        originEvents:posts.map(post=>({daemon_seq:post.daemonSeq}))}),
    });
  });
  const names = ()=>[...s.window.document.querySelectorAll('[data-assistant-thread-open]')].map(el=>el.title);
  await eventually(()=>calls.length);
  assert.deepEqual(calls,[ids[1]],'the rows touching the top and bottom are outside the viewport');
  assert.deepEqual(names(),['Title 0','Title 1','Title 2']);
  const scroller = s.$('[data-pane=assistant] .thread');
  first = 2;
  scroller.dispatchEvent(new s.window.Event('scroll'));
  await eventually(()=>calls.includes(ids[2]));
  scroller.dispatchEvent(new s.window.Event('scroll'));
  await flush(); await flush();
  assert.deepEqual(calls,[ids[1],ids[2]],'scrolling within the same visible set does not repeat exact reads');
  assert.deepEqual(names(),['Title 0','Title 1','Title 2']);
});
