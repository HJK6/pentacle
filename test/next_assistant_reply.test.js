'use strict';

// A reply from the assistant chat to a thread, on the mounted shell with the
// real chat store, transcript view and thread outbox. Only the bridge is synthetic.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { createRequire } = require('node:module');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const { fakeIndexedDB } = require('./helpers/thread_indexed_db');

const entry = require.resolve('../renderer/next/entry');
const entryRequire = createRequire(entry);
const flush = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 25; i++) await flush(); };
const HOME = 'assistant:assistant', LEAD = { stream_id: 'local:lead', generation: 'generation-lead' };
const THREAD = wire.show.thread_id, OTHER = 'thr-' + 'b'.repeat(32), LINE = 'publication:tapped-line';
const NOTICE = 'Check delivery in the thread.';
const ROUTES = ['native', 'record', 'append'];
const FAILED = { ok: false, error: 'backend_refused' };

let bundle;
function installStore(window) {
  bundle ??= require('esbuild').buildSync({ entryPoints: [require.resolve('../renderer/src/chat_core_entry.ts')],
    bundle: true, format: 'iife', platform: 'browser', write: false }).outputFiles[0].text;
  new Function('globalThis', 'window', 'document', bundle)(window, window, window.document);
}

async function eventually(read, what = String(read)) {
  // By the clock, not by turns: beside other work a hash or a timer can need many of them.
  const end = Date.now() + 3000;
  for (let i = 0; Date.now() < end && !read(); i++) await (i % 20 === 19 ? new Promise(resolve => setTimeout(resolve, 1)) : flush());
  assert.ok(read(), what);
  return read();
}

// `send` answers the chat bridge and `append` the thread bridge, once per message.
// `modules` wraps what the page loads, by the name it asks for.
async function shell(t, { route = 'native', capabilities = {}, send = () => ({ ok: true }), append, commit, transcribe,
  indexedDB = fakeIndexedDB(), modules = {}, firstAccount = 'a'.repeat(64), connecting = false } = {}) {
  const dom = new JSDOM('<main id="app"></main>', { url: 'https://fixture.invalid/next/', runScripts: 'outside-only', pretendToBeVisual: true });
  const { window } = dom;
  const state = { route, namespace: firstAccount, epoch: 1, open: true, level: 0.5, clock: 0 };
  const sends = [], appends = [], commits = [], uploads = [];
  // As in the browser: the page starts while its connection is still being made.
  if (connecting) { state.open = false; state.list = flush().then(() => { state.open = true; }); }
  const sessions = [
    { stream_id: HOME, session_kind: 'assistant_composite', session_generation: 'generation-home', title: 'Assistant',
      visibility: 'visible', provider: 'composite', host: 'assistant', session_name: 'assistant', online: true, capabilities },
    { stream_id: LEAD.stream_id, session_generation: LEAD.generation, session_kind: 'session', title: 'Lead',
      visibility: 'default', provider: 'codex', host: 'local', session_name: 'lead', online: true },
  ];
  const line = (thread, message_id, daemon_seq) => ({ stream_id: HOME, kind: 'ASSIST_TEXT', message_id, daemon_seq,
    provider: 'composite', session_kind: 'assistant_composite', timestamp: '2026-12-23T07:00:0' + daemon_seq + 'Z',
    text: 'Answer ' + daemon_seq, raw: { assistant_composite: true, publish_kind: 'prose', thread_origin: { direction: 'from', thread_id: thread } } });
  const events = [line(OTHER, 'publication:other-line', 4), line(THREAD, LINE, 5)];
  const snapshot = () => ({ connected: true, sessions: structuredClone(sessions), ...(state.lanes && { work_lanes: { lanes: state.lanes } }) });
  let frame = () => {}, disconnect, reconnect;
  window.innerWidth = 1440;
  // jsdom has no layout. Both synthetic posts are in the visible Home viewport.
  const rect = window.Element.prototype.getBoundingClientRect;
  window.Element.prototype.getBoundingClientRect = function () {
    if (this.matches('[data-pane=assistant] .thread, [data-pane=assistant] [data-transcript-key]')) {
      return new window.DOMRect(0, 0, 400, 100);
    }
    return rect.call(this);
  };
  window.Map = Map;
  window.isSecureContext = true;
  window.requestAnimationFrame = fn => setImmediate(fn);
  window.ResizeObserver = class { observe() {} disconnect() {} };
  window.fetch = async () => { throw new Error('offline'); };
  window.indexedDB = indexedDB;
  window.URL.createObjectURL = () => 'blob:picture';
  window.URL.revokeObjectURL = () => {};
  window.Image = class { set src(_) { this.naturalWidth = 3; this.naturalHeight = 2; setImmediate(() => this.onload()); } };
  window.performance.now = () => state.clock;
  const later = window.setTimeout, intervals = [], every = window.setInterval;
  window.setInterval = (fn, ms) => { intervals.push([ms, fn]); return every(fn, ms); };
  window.setTimeout = (fn, ms) => later(fn, state.fast ? 1 : ms);
  Object.defineProperty(window.navigator, 'mediaDevices', { value: { getUserMedia: async () => ({ getTracks: () => [{ readyState: 'live', stop() {} }] }) } });
  window.AudioContext = class {
    sampleRate = 16000; destination = {};
    resume = async () => {}; close = async () => {};
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createAnalyser() { return { getFloatTimeDomainData: samples => samples.fill(state.level), disconnect() {} }; }
    createScriptProcessor() { return { connect() {}, disconnect() {} }; }
  };
  const shown = id => {
    const show = { ...wire.show, thread_id: id, canonical_thread_id: id, title: id === THREAD ? 'Existing' : 'Second',
      filing: { ...wire.show.filing, mark: id } };
    if (state.route === 'native') return { ...show, chat: LEAD, lead: LEAD, append_protocol: 'composite_v2', append_target: null };
    if (state.route === 'record') return { ...show, append_protocol: 'composite_v2', append_target: null, media_protocol: 'thread_media_v1' };
    return show;
  };
  installStore(window);
  const store = window.PentacleChatStore;
  const scope = () => ({ namespace: state.namespace, connectionGeneration: String(state.epoch) });
  window.cc = {
    // `state.list` holds back the first answer of a connection.
    getChatStreamState: async () => { await state.list; return snapshot(); },
    onChatStreamFrame(fn) { frame = fn; }, onPtyData() {}, onDisconnect(fn) { disconnect = fn; }, onReconnect(fn) { reconnect = fn; },
    promptList: async () => ({ ok: true, questions: [] }), chatSpawnCatalog: async () => ({ ok: false }), getBuild: async () => null,
    requestStreamEvents: async args => {
      const mine = args.streamId === HOME ? events : [];
      if (!args.originsOnly) frame({ type: 'stream_events', stream_id: args.streamId, events: structuredClone(mine) });
      return { ok: true, complete: true, stream_id: args.streamId, received: mine.length, exhausted: true, originEvents: structuredClone(mine) };
    },
    chatSendCorrelated: async (host, session, text, requestId, optimisticId, attachments, options) => {
      const call = { stream: options.stream_id, text, requestId, optimisticId, attachments, options };
      sends.push(call);
      return send(call, sends.length);
    },
    chatUploadBlob: async payload => { uploads.push(payload); return { ok: true, blob_sha: 'a'.repeat(64) }; },
    chatTranscribeBlob: async payload => transcribe ? transcribe(payload) : { ok: true, text: 'spoken words' },
    chatOutboundCommit: async unit => { commits.push(unit); return commit ? commit(unit) : { ok: false, error_code: 'unsupported' }; },
    chatOutboundGet: async () => ({ ok: true, state: 'committed' }), chatOutboundCancel: async () => ({ ok: true }),
    webConnectionState: () => ({ open: state.open, epoch: state.epoch }),
    threadScopeGet: async () => state.open && state.namespace ? scope() : null,
    threadList: async (_, view) => ({ ...wire.list, view, threads: [
      { ...wire.list.threads[0] }, { ...wire.list.threads[0], thread_id: OTHER, canonical_thread_id: OTHER, title: 'Second',
        filing: { ...wire.list.threads[0].filing, mark: OTHER } } ] }),
    threadShow: async (_, id, protocol, mode) => {
      const show = shown(id);
      if (mode !== 'refresh' || state.route === 'native') return show;
      const { append_protocol, append_target, ...passive } = show;
      return { ...passive, read_reply_route: state.route === 'record' ? { kind: 'record' } : { kind: 'append', binding: append_target } };
    },
    threadTimeline: async (_, id) => ({ ...wire.timeline, thread: id, entries: [], next_key: null }),
    threadPending: async (_, id, requestId) => ({ type: 'thread_ledger.thread.pending.v2.ok', thread_id: id, request_id: requestId, pending: [], next_key: null }),
    threadStatusV2: async (_, id, original, requestId) => ({ type: 'thread_ledger.thread.append.status.v2.ok', thread_id: id,
      request_id: requestId, original_request_id: original, state: 'unknown' }),
    threadStatus: async (_, id, original, requestId) => ({ type: 'thread_ledger.thread.append.status.ok', thread_id: id,
      request_id: requestId, original_request_id: original, state: 'unknown' }),
    threadAppend: async (_, payload) => {
      appends.push(payload);
      if (append) return append(payload, appends.length);
      return { type: payload.type ?? 'thread_ledger.thread.append.v1', thread_id: payload.thread_id, request_id: payload.request_id,
        dispatch_id: 'dispatch', ...(payload.type?.endsWith('v2') ? { type: payload.type + '.ok', state: 'saved' }
          : { type: 'thread_ledger.thread.append.v1.ok', state: 'admitted' }) };
    },
  };
  const loadModule = id => {
    if (id === '../web_cc') return { installWebCc() {} };
    // The terminal's code never arrives, so a card in terminal view keeps the field that waits for it.
    if (id === './terminal_library') return { createTerminalLibrary: () => ({ load: () => new Promise(() => {}) }) };
    return modules[id] ? modules[id](entryRequire(id)) : entryRequire(id);
  };
  window.Function('require', fs.readFileSync(entry, 'utf8'))(loadModule);
  t.after(async () => { store.dispose(); await flush(); window.close(); });
  const $ = css => window.document.querySelector(css);
  const s = { window, $, store, state, sends, appends, commits, uploads, sessions, indexedDB,
    pane: '[data-pane=assistant]',
    frame: value => frame(value),
    inventory() { frame({ type: 'session.inventory', sessions: structuredClone(sessions) }); },
    disconnect() { state.open = false; disconnect({ epoch: state.epoch }); },
    reconnect() { state.epoch++; state.open = true; reconnect({ epoch: state.epoch }); },
    halfMinute: () => intervals.filter(([ms]) => ms === 30000).forEach(([, fn]) => fn()),
    // The daemon goes away and comes back behind an open page connection.
    daemonAway() { frame({ connected: false }); },
    daemonBack() {
      frame({ type: '__reconnect', generation: state.daemon ?? 0, next_generation: state.daemon = (state.daemon ?? 0) + 1 });
      return () => frame({ type: 'snapshot', ...snapshot() });
    },
    label: () => $('.assistant-thread-address'),
    title: () => $('.assistant-thread-address-heading span')?.textContent,
    notice: () => { const node = $('.assistant-thread-address-error'); return node.hidden ? '' : node.textContent; },
    box: () => [...window.document.querySelectorAll('[data-pane=assistant] .composer-host [data-next-message]')].at(-1),
    button: name => [...window.document.querySelectorAll(`[data-pane=assistant] .composer-host [data-next-${name}]`)].at(-1),
    type(text) { const box = s.box(); box.value = text; box.dispatchEvent(new window.Event('input', { bubbles: true })); return box; },
    enter() { s.box().dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true })); },
    rows: stream => Object.values(store.getState().optimisticSends || {}).filter(row => row.stream_id === stream),
    left: () => sends.length + appends.length,
    async reply(thread = THREAD) {
      (await eventually(() => $(`[data-assistant-thread-reply="${thread}"]`), 'Reply control')).click();
      await eventually(() => s.label()?.querySelector('[data-next-message]') || (s.label() && s.home()), 'reply label');
      await settle();
    },
    // With the flag the ordinary composer stays; without it the label holds its own.
    home: () => s.box() && !s.label()?.contains(s.box()),
    async picture() {
      const input = s.button('file-input');
      Object.defineProperty(input, 'files', { configurable: true, value: [new window.File(['bytes'], 'note.png', { type: 'image/png' })] });
      input.dispatchEvent(new window.Event('change', { bubbles: true }));
      await eventually(() => $('[data-pane=assistant] .composer-host .next-composer-attachment'), 'picture chip');
    },
    async record() {
      s.button('mic').click();
      await eventually(() => $('[data-next-voice-send]'), 'recording');
      state.clock += 1000;
    },
    async voice() { await s.record(); $('[data-next-voice-send]').click(); },
  };
  await eventually(() => (!firstAccount || $('[data-assistant-thread-reply]')) && s.box(), 'assistant chat with a reply control');
  return s;
}

for (const route of ROUTES) {
  test(`${route}: one send closes the reply label and brings back the assistant draft`, async t => {
    const s = await shell(t, { route });
    s.type('Draft for the assistant');
    await s.reply();
    assert.notEqual(s.box().value, 'Draft for the assistant');
    s.type('Words for the thread').focus();
    s.button('send').click();
    await eventually(() => s.left(), 'message left');
    await eventually(() => !s.label(), 'label closed');
    await settle();
    assert.equal(s.box().value, 'Draft for the assistant');
    assert.equal(s.window.document.activeElement, s.box(), 'the keyboard stays at the composer');
    assert.equal(s.left(), 1);
    if (route === 'native') assert.deepEqual([s.sends[0].stream, s.sends[0].text], [LEAD.stream_id, 'Words for the thread']);
    else assert.equal(s.appends[0].input, 'Words for the thread');
    assert.equal(s.notice(), '', 'an ordinary send needs no notice');
    await s.reply();
    assert.equal(s.box().value, '', 'the sent words are not a draft again');
  });

  test(`${route}: a second tap or Enter sends nothing, also not the assistant draft under it`, async t => {
    const s = await shell(t, { route });
    s.type('Draft for the assistant');
    await s.reply();
    s.type('Once').focus();
    s.button('send').click(); s.button('send').click();
    await eventually(() => !s.label(), 'label closed');
    s.state.clock += 120;
    s.button('send').click(); s.enter();
    await settle();
    assert.equal(s.left(), 1);
    assert.equal(s.box().value, 'Draft for the assistant');
    s.state.clock += 1000;
    s.button('send').click();
    await eventually(() => s.left() === 2, 'the assistant draft can be sent afterwards');
    assert.deepEqual([s.sends.at(-1).stream, s.sends.at(-1).text], [HOME, 'Draft for the assistant']);
  });

  test(`${route}: a send refused before it leaves keeps the label and the words`, async t => {
    const s = await shell(t, { route });
    await s.reply();
    s.type('Not yet');
    s.window.cc.threadShow = async () => { throw Object.assign(new Error('Thread unavailable'), { code: 'timeout' }); };
    s.button('send').click();
    await settle();
    assert.equal(s.left(), 0);
    assert.ok(s.label());
    assert.equal(s.box().value, 'Not yet');
    assert.equal(s.notice(), '');
  });

  test(`${route}: a reply that fails after the label closed says so at the assistant composer`, async t => {
    let answer;
    const held = () => new Promise(resolve => { answer = resolve; });
    const s = await shell(t, { route, send: held, append: held });
    await s.reply();
    s.type('Will fail');
    s.button('send').click();
    await eventually(() => answer && !s.label(), 'label closed while the answer is open');
    await settle();
    assert.equal(s.notice(), '');
    answer(route === 'native' ? FAILED : { type: 'thread_ledger.error', error_code: 'internal' });
    await eventually(() => s.notice(), 'notice');
    assert.equal(s.notice(), NOTICE);
    assert.equal(s.label(), null);
    if (route === 'native') assert.equal(s.rows(LEAD.stream_id)[0].status, 'failed');
    await s.reply(OTHER);
    assert.equal(s.notice(), '', 'the next reply takes the notice away');
  });

  test(`${route}: words typed after the tap keep the label open`, async t => {
    let answer;
    const held = () => new Promise(resolve => { answer = resolve; });
    const s = await shell(t, { route, send: held, append: held });
    const show = s.window.cc.threadShow;
    let proceed;
    const gate = new Promise(resolve => { proceed = resolve; });
    await s.reply();
    s.window.cc.threadShow = async (...args) => { await gate; return show(...args); };
    s.type('First');
    s.button('send').click();
    await flush();
    s.type('First and more');
    proceed();
    await eventually(() => answer, 'first message left');
    await settle();
    assert.ok(s.label());
    assert.equal(s.box().value, 'First and more');
    assert.equal(s.left(), 1);
  });

  test(`${route}: a late answer cannot close a newer reply`, async t => {
    let answer;
    const held = () => new Promise(resolve => { answer ??= resolve; });
    const s = await shell(t, { route, send: held, append: held });
    await s.reply();
    s.type('To the first');
    s.button('send').click();
    await eventually(() => answer && !s.label(), 'label closed');
    await s.reply(OTHER);
    s.type('For the second');
    answer(route === 'native' ? { ok: true } : { type: 'thread_ledger.error', error_code: 'internal' });
    await settle();
    assert.equal(s.title(), 'Reply in Second');
    assert.equal(s.box().value, 'For the second');
    assert.equal(s.notice(), route === 'native' ? '' : NOTICE);
  });

  test(`${route}: Cancel keeps its rule and an answer after it changes nothing`, async t => {
    const s = await shell(t, { route });
    s.type('Draft for the assistant');
    await s.reply();
    s.type('Unsent words');
    await settle();
    s.$('[aria-label="Cancel thread reply"]').click();
    assert.equal(s.label(), null);
    assert.equal(s.box().value, 'Draft for the assistant');
    await s.reply();
    assert.equal(s.box().value, 'Unsent words');
    assert.equal(s.left(), 0);
  });
}

for (const route of ['native', 'record']) test(`${route}: a picture reply closes the label with its chip`, async t => {
  const s = await shell(t, { route });
  await s.reply();
  await s.picture();
  s.button('send').click();
  await eventually(() => s.left() && !s.label(), 'label closed');
  await settle();
  const sent = route === 'native' ? s.sends[0].attachments : s.appends[0].attachments;
  assert.equal(sent.length, 1);
  assert.equal(s.$('[data-pane=assistant] .composer-host .next-composer-attachment'), null);
});

for (const route of ['native', 'record']) test(`${route}: a voice reply closes the label when it is sent, not before`, async t => {
  let words;
  const s = await shell(t, { route, transcribe: () => new Promise(resolve => { words = resolve; }) });
  s.type('Draft for the assistant');
  await s.reply();
  await s.voice();
  await eventually(() => words, 'transcription started');
  assert.ok(s.label(), 'the recording is still in the box');
  words({ ok: true, text: 'spoken words' });
  await eventually(() => s.left() && !s.label(), 'label closed');
  await settle();
  assert.equal(s.left(), 1);
  assert.equal(route === 'native' ? s.sends[0].text : s.appends[0].input, 'spoken words');
  assert.equal(s.box().value, 'Draft for the assistant');
  assert.equal(s.$('[data-next-voice-pending]'), null);
  assert.equal(s.notice(), '');
});

test('native: a voice reply refused after the label closed shows the notice', async t => {
  const s = await shell(t, { send: () => FAILED });
  await s.reply();
  await s.voice();
  await eventually(() => !s.label(), 'label closed');
  await eventually(() => s.notice(), 'notice');
  assert.equal(s.notice(), NOTICE);
});

test('record: a late receipt takes the notice away', async t => {
  const s = await shell(t, { route: 'record', append: () => { throw new Error('receipt lost'); } });
  s.state.fast = true;
  await s.reply();
  s.type('Arrived after all');
  s.button('send').click();
  await eventually(() => s.notice(), 'notice');
  assert.equal(s.label(), null);
  s.window.cc.threadStatusV2 = async (_, id, original, requestId) => ({ type: 'thread_ledger.thread.append.status.v2.ok', thread_id: id,
    request_id: requestId, original_request_id: original, state: 'saved', dispatch_id: 'dispatch' });
  await eventually(() => !s.notice(), 'notice gone');
  assert.equal(new Set(s.appends.map(row => row.request_id)).size, 1, 'one message');
});

test('record: Retry on the thread page takes the notice away', async t => {
  const s = await shell(t, { route: 'record' });
  await s.reply();
  Object.defineProperty(s.window.navigator, 'onLine', { configurable: true, value: false });
  s.type('Saved here');
  s.button('send').click();
  await eventually(() => s.notice(), 'notice');
  Object.defineProperty(s.window.navigator, 'onLine', { configurable: true, value: true });
  s.$('[aria-label=Threads]').click();
  (await eventually(() => s.$(`.popover [data-thread-id="${THREAD}"]`), 'thread row')).click();
  (await eventually(() => s.$('.threads-detail .slot-chat-send-retry'), 'Retry on the thread page')).click();
  await eventually(() => s.left() === 1 && !s.notice(), 'notice gone');
});

test('two failed replies keep the notice until neither needs it', async t => {
  const answers = [];
  const s = await shell(t, { send: () => new Promise(resolve => { answers.push(resolve); }) });
  for (const [index, thread] of [THREAD, OTHER].entries()) {
    await s.reply(thread);
    s.type('Reply ' + index);
    s.button('send').click();
    await eventually(() => answers.length === index + 1 && !s.label(), 'label closed');
    s.state.clock += 1000;
  }
  answers[0](FAILED); answers[1](FAILED);
  await eventually(() => s.rows(LEAD.stream_id).every(row => row.status === 'failed'));
  assert.equal(s.notice(), NOTICE);
  const again = async index => {
    s.store.retryOptimisticSend(s.rows(LEAD.stream_id).find(row => row.text === 'Reply ' + index).optimistic_id);
    await eventually(() => answers.length === 3 + index);
    answers[2 + index]({ ok: true });
    await settle();
  };
  await again(0);
  assert.equal(s.notice(), NOTICE);
  await again(1);
  assert.equal(s.notice(), '');
});

for (const route of ['native', 'record']) test(`${route}: a discarded recording keeps the label`, async t => {
  const s = await shell(t, { route });
  await s.reply();
  await s.record();
  assert.ok(s.label(), 'recording alone closes nothing');
  s.$('[data-next-voice-cancel]').click();
  await settle();
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.left(), 0);
});

test('native: a failed reply that is sent again takes its notice away', async t => {
  const s = await shell(t, { send: (_, count) => count === 1 ? FAILED : { ok: true } });
  await s.reply();
  s.type('Again');
  s.button('send').click();
  await eventually(() => s.notice(), 'notice');
  s.store.retryOptimisticSend(s.rows(LEAD.stream_id)[0].optimistic_id);
  await eventually(() => s.sends.length === 2 && !s.notice(), 'notice gone');
  await settle();
  assert.equal(s.notice(), '');
});

test('a voice message still under way keeps the label when words are sent beside it', async t => {
  let words;
  const s = await shell(t, { transcribe: () => new Promise(resolve => { words = resolve; }) });
  await s.reply();
  await s.voice();
  await eventually(() => words, 'transcription started');
  s.type('Typed beside it');
  s.button('send').click();
  await eventually(() => s.left() === 1, 'words sent');
  await settle();
  assert.ok(s.label(), 'closing now would throw the recording away');
  words({ ok: true, text: 'spoken words' });
  await eventually(() => s.left() === 2 && !s.label(), 'label closed after the voice message');
});

test('a notice does not follow into another account', async t => {
  const s = await shell(t, { send: () => FAILED });
  await s.reply();
  s.type('Mine');
  s.button('send').click();
  await eventually(() => s.notice(), 'notice');
  s.disconnect();
  s.state.namespace = 'c'.repeat(64);
  s.reconnect();
  await eventually(() => !s.notice(), 'notice gone');
});

test('record: a reply saved while offline closes the label and points to the thread', async t => {
  const s = await shell(t, { route: 'record' });
  await s.reply();
  Object.defineProperty(s.window.navigator, 'onLine', { configurable: true, value: false });
  s.type('Saved here');
  s.button('send').click();
  await eventually(() => !s.label(), 'label closed');
  await eventually(() => s.notice(), 'notice');
  assert.equal(s.appends.length, 0);
  assert.equal(s.notice(), NOTICE);
});

test('record: after a restart the assistant composer is the ordinary one and the reply is not sent again', async t => {
  const first = await shell(t, { route: 'record', append: () => new Promise(() => {}) });
  await first.reply();
  first.type('Before the restart');
  first.button('send').click();
  await eventually(() => first.left() && !first.label(), 'label closed');
  const second = await shell(t, { route: 'record', indexedDB: first.indexedDB });
  assert.equal(second.label(), null);
  assert.equal(second.box().value, '');
  await second.reply();
  assert.equal(second.box().value, '');
  assert.match(second.$('.assistant-thread-delivery').textContent, /Before the restart/);
  assert.equal(second.left(), 0);
});

// With home_direct_reply_v1 a reply is an ordinary assistant message that names the tapped line.
const DIRECT = { capabilities: { home_direct_reply_v1: true } };
const homeText = s => s.$('[data-pane=assistant] .thread-inner').textContent;

for (const route of ROUTES) {
  const home = { thread_home_v2: true, protected_home_v1: true };
  for (const flag of [undefined, false]) {
    test(`protected Home, ${route}: a new reply with the flag ${flag === undefined ? 'missing' : 'false'} keeps the draft and sends nowhere`, async t => {
      const capabilities = flag === undefined ? { ...home } : { ...home, home_direct_reply_v1: false };
      const s = await shell(t, { route, capabilities });
      const box = s.type('Draft in Home');
      await s.reply();
      assert.equal(s.title(), 'Thread reply unavailable');
      assert.equal(s.notice(), 'Thread unavailable. Your draft is saved.');
      assert.equal(s.box(), box);
      assert.equal(box.value, 'Draft in Home');
      s.button('send').click();
      s.enter();
      await settle();
      assert.equal(s.left(), 0);
      assert.equal(s.rows(HOME).length + s.rows(LEAD.stream_id).length, 0);
      assert.equal(s.box().value, 'Draft in Home');
    });
  }

  test(`protected Home, ${route}: an enabled reply sends once to Home with the tapped parent`, async t => {
    const s = await shell(t, { route, capabilities: { ...home, home_direct_reply_v1: true } });
    await s.reply();
    s.type('Follow up in Home');
    s.button('send').click();
    await eventually(() => s.left() && !s.label(), 'reply sent');
    await settle();
    assert.equal(s.appends.length, 0);
    assert.deepEqual(s.sends.map(call => [call.stream, call.text, call.options.reply_to_message_id]),
      [[HOME, 'Follow up in Home', LINE]]);
    assert.equal(s.rows(LEAD.stream_id).length, 0);
    assert.equal(s.rows(HOME).length, 1);
    assert.match(homeText(s), /Follow up in Home/);
  });
}

test('protected Home: Cancel after a refused tap keeps the draft and clears the parent', async t => {
  const s = await shell(t, { capabilities: { thread_home_v2: true, protected_home_v1: true } });
  const box = s.type('Keep these words');
  await s.reply();
  assert.equal(s.title(), 'Thread reply unavailable');
  s.$('[aria-label="Cancel thread reply"]').click();
  assert.equal(s.label(), null);
  assert.equal(s.notice(), '');
  assert.equal(s.box(), box);
  assert.equal(box.value, 'Keep these words');
  assert.equal(s.left(), 0);
  s.button('send').click();
  await eventually(() => s.left() === 1);
  assert.deepEqual(s.sends.map(call => [call.stream, call.text, call.options.reply_to_message_id]),
    [[HOME, 'Keep these words', undefined]]);
});

for (const route of ROUTES) test(`flag, ${route}: the reply is one assistant message with the tapped line`, async t => {
  const s = await shell(t, { ...DIRECT, route });
  const box = s.type('Typed before Reply');
  await s.reply();
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.box(), box, 'the ordinary composer stays');
  assert.equal(box.value, 'Typed before Reply');
  s.button('send').click(); s.button('send').click();
  await eventually(() => s.left() && !s.label(), 'label closed');
  await settle();
  assert.equal(s.left(), 1);
  assert.equal(s.appends.length, 0);
  assert.deepEqual([s.sends[0].stream, s.sends[0].text], [HOME, 'Typed before Reply']);
  assert.equal(s.sends[0].options.reply_to_message_id, LINE);
  assert.equal(s.sends[0].options.reply_to_question_id, undefined);
  assert.equal(s.rows(LEAD.stream_id).length, 0);
  assert.equal(s.rows(HOME).length, 1);
  assert.match(homeText(s), /Typed before Reply/);
  assert.equal(s.box(), box);
  assert.equal(box.value, '');
  s.state.clock += 1000;
  s.type('Ordinary again');
  s.button('send').click();
  await eventually(() => s.left() === 2);
  assert.equal(s.sends[1].options.reply_to_message_id, undefined);
});

test('flag: Cancel takes only the label away and keeps the words', async t => {
  const s = await shell(t, DIRECT);
  s.type('Kept');
  await s.reply();
  await s.reply(OTHER);
  assert.equal(s.window.document.querySelectorAll('.assistant-thread-address').length, 1);
  assert.equal(s.title(), 'Reply in Second');
  s.$('[aria-label="Cancel thread reply"]').click();
  assert.equal(s.label(), null);
  assert.equal(s.box().value, 'Kept');
  s.button('send').click();
  await eventually(() => s.left() === 1);
  assert.equal(s.sends[0].options.reply_to_message_id, undefined);
});

test('flag: a picture goes with the same message', async t => {
  const s = await shell(t, DIRECT);
  await s.reply();
  await s.picture();
  s.button('send').click();
  await eventually(() => s.left() && !s.label(), 'label closed');
  assert.deepEqual([s.sends[0].stream, s.sends[0].attachments.length, s.sends[0].options.reply_to_message_id], [HOME, 1, LINE]);
});

test('flag: words added while a picture uploads keep the label open', async t => {
  const s = await shell(t, DIRECT);
  let uploaded;
  s.window.cc.chatUploadBlob = () => new Promise(resolve => { uploaded = resolve; });
  await s.reply();
  await s.picture();
  s.button('send').click();
  await eventually(() => uploaded);
  s.type('One more thing');
  uploaded({ ok: true, blob_sha: 'a'.repeat(64) });
  await eventually(() => s.left() === 1);
  await settle();
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.box().value, 'One more thing');
});

test('flag: a refusal stays in the assistant chat as failed and Retry keeps its path', async t => {
  const refused = { ok: false, error: 'assistant_explicit_reply_unresolved' };
  const s = await shell(t, { ...DIRECT, send: () => refused });
  await s.reply();
  s.type('Refused words');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  assert.equal(s.label(), null);
  assert.match(homeText(s), /Refused words/);
  assert.equal(s.notice(), '', 'the failed row is in this chat');
  (await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-retry'))).click();
  await eventually(() => s.sends.length === 2 && s.rows(HOME)[0].status === 'failed');
  assert.deepEqual([s.sends[1].stream, s.sends[1].options.reply_to_message_id], [HOME, LINE]);
  assert.equal(s.rows(LEAD.stream_id).length + s.appends.length, 0);
});

test('flag: a change of the lead or a short disconnect does not lock the label, another account does', async t => {
  const s = await shell(t, DIRECT);
  await s.reply();
  s.type('Still a reply');
  s.window.cc.threadShow = async (_, id) => ({ ...wire.show, thread_id: id, canonical_thread_id: id, chat: null, lead: null, lead_qualifies: false,
    append_protocol: 'composite_v2', append_target: null });
  s.sessions.splice(1, 1);
  s.inventory();
  s.disconnect(); s.reconnect();
  await settle(); await settle();
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.box().value, 'Still a reply');
  s.button('send').click();
  await eventually(() => s.left() === 1 && !s.label(), 'label closed');
  assert.deepEqual([s.sends[0].stream, s.sends[0].options.reply_to_message_id], [HOME, LINE]);
  const other = await shell(t, DIRECT);
  await other.reply();
  other.type('Mine');
  other.disconnect();
  other.state.namespace = 'c'.repeat(64);
  other.reconnect();
  await eventually(() => other.title() === 'Thread reply unavailable', 'locked label');
  await settle();
  assert.equal(other.box().value, '', 'the words left with their account');
  other.disconnect();
  other.state.namespace = 'a'.repeat(64);
  other.reconnect();
  await settle(); await settle();
  assert.equal(other.box().value, 'Mine');
});

test('flag: a held message goes out again on its own path after a reconnect', async t => {
  const lost = Object.assign(new Error('pentacle web host connection lost'), { code: 'pentacle_web_host_connection_lost', webEpoch: 1 });
  const s = await shell(t, { ...DIRECT, send: (_, count) => { if (count === 1) throw lost; return { ok: true }; } });
  await s.reply();
  s.type('Held words');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'indeterminate', 'held');
  s.disconnect(); s.reconnect();
  await eventually(() => s.left() === 2, 'sent again');
  assert.equal(s.sends[1].requestId, s.sends[0].requestId);
  assert.deepEqual([s.sends[1].stream, s.sends[1].options.reply_to_message_id], [HOME, LINE]);
});

test('flag: a held message whose flag is gone fails in the assistant chat and is not sent another way', async t => {
  const lost = Object.assign(new Error('pentacle web host connection lost'), { code: 'pentacle_web_host_connection_lost', webEpoch: 1 });
  const s = await shell(t, { ...DIRECT, send: () => { throw lost; } });
  s.window.cc.chatSendReceipt = async () => ({ ok: true, found: false });
  await s.reply();
  s.type('Held words');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'indeterminate', 'held');
  s.disconnect();
  s.sessions[0].capabilities = {};
  s.reconnect();
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  await settle();
  assert.equal(s.left(), 1);
  assert.match(homeText(s), /Held words/);
  await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-retry')).then(button => button.click());
  await settle();
  assert.equal(s.left(), 1);
  assert.equal(s.rows(HOME)[0].status, 'failed');
});

test('flag: a change while the label is open locks it and keeps the words', async t => {
  const s = await shell(t, DIRECT);
  await s.reply();
  s.type('Words stay');
  s.sessions[0].capabilities = {};
  s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  assert.equal(s.box().value, 'Words stay');
  s.button('send').click();
  await settle();
  assert.equal(s.left(), 0);
  assert.equal(s.notice(), 'Thread unavailable. Your draft is saved.');
  s.$('[aria-label="Cancel thread reply"]').click();
  assert.equal(s.notice(), '');
  assert.equal(s.box().value, 'Words stay');
  s.button('send').click();
  await eventually(() => s.left() === 1);
  assert.equal(s.sends[0].options.reply_to_message_id, undefined);
});

for (const route of ROUTES) test(`${route}: the flag that appears while the label is open locks it`, async t => {
  const s = await shell(t, { route });
  await s.reply();
  s.type('For the direct way');
  s.sessions[0].capabilities = { home_direct_reply_v1: true };
  s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  await settle();
  assert.equal(s.left(), 0);
  s.$('[aria-label="Cancel thread reply"]').click();
  await s.reply();
  s.type('The new way');
  s.button('send').click();
  await eventually(() => s.left() === 1);
  assert.deepEqual([s.sends[0].stream, s.sends[0].options.reply_to_message_id], [HOME, LINE]);
});

test('flag: a voice reply sent by the page names the tapped line', async t => {
  let words;
  const s = await shell(t, { ...DIRECT, transcribe: () => new Promise(resolve => { words = resolve; }) });
  await s.reply();
  await s.voice();
  await eventually(() => words, 'transcription started');
  assert.ok(s.label());
  words({ ok: true, text: 'spoken words' });
  await eventually(() => s.left() === 1 && !s.label(), 'label closed');
  assert.deepEqual([s.sends[0].stream, s.sends[0].text, s.sends[0].options.reply_to_message_id], [HOME, 'spoken words', LINE]);
  assert.equal(s.sends[0].options.meta.voice.duration_s, 1);
  assert.equal(s.appends.length, 0);
});

test('flag: a voice reply the service sends carries the line in its mandate only', async t => {
  const s = await shell(t, { ...DIRECT, commit: () => ({ ok: true, server_send: true }) });
  await s.reply();
  await s.voice();
  await eventually(() => s.commits.length === 1 && !s.label(), 'label closed');
  assert.equal(s.commits[0].send_mandate.reply_to_message_id, LINE);
  assert.equal('reply_to_question_id' in s.commits[0].send_mandate, false);
  assert.equal(JSON.stringify(s.commits[0].voice_operation).includes(LINE), false);
  assert.equal(s.left(), 0);
  s.state.clock += 1000;
  await s.voice();
  await eventually(() => s.commits.length === 2);
  assert.equal('reply_to_message_id' in s.commits[1].send_mandate, false, 'an ordinary recording is unchanged');
});

test('flag: a voice reply the service gives back is sent once by the page with the same line', async t => {
  const s = await shell(t, { ...DIRECT, commit: () => ({ ok: true, server_send: true }) });
  s.window.cc.chatOutboundGet = async () => ({ ok: true, state: 'failed', milestones: { server_finish_failed_code: 'transcribe_unavailable' } });
  await s.reply();
  await s.voice();
  (await eventually(() => s.$('[data-next-voice-retry]'), 'Retry')).click();
  await eventually(() => s.left() === 1 && !s.label(), 'label closed');
  assert.equal(s.commits.length, 1);
  assert.equal(s.sends[0].requestId, s.commits[0].send_mandate.request_id);
  assert.equal(s.sends[0].options.reply_to_message_id, LINE);
});

test('flag: a voice reply whose flag is gone stays with Retry and takes no other way', async t => {
  let words;
  const s = await shell(t, { ...DIRECT, transcribe: () => new Promise(resolve => { words = resolve; }) });
  await s.reply();
  await s.voice();
  await eventually(() => words, 'transcription started');
  s.sessions[0].capabilities = {};
  s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  words({ ok: true, text: 'spoken words' });
  await eventually(() => s.$('[data-next-voice-retry]'), 'Retry');
  assert.equal(s.left(), 0);
  s.sessions[0].capabilities = { ...DIRECT.capabilities };
  s.inventory();
  await settle();
  s.$('[data-next-voice-retry]').click();
  await eventually(() => s.left() === 1);
  assert.equal(s.sends[0].options.reply_to_message_id, LINE);
});

test('flag: a locked label starts no recording, a discarded one keeps the label', async t => {
  const s = await shell(t, DIRECT);
  await s.reply();
  await s.record();
  s.$('[data-next-voice-cancel]').click();
  await settle();
  assert.equal(s.title(), 'Reply in Existing');
  s.sessions[0].capabilities = {};
  s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  s.button('mic').click();
  await settle();
  assert.equal(s.$('[data-next-voice-send]'), null);
  assert.equal(s.left() + s.commits.length, 0);
});

const OFFLINE = 'Not connected. Try again when the connection is back.';
const LOST = () => Object.assign(new Error('pentacle web host connection lost'), { code: 'pentacle_web_host_connection_lost', webEpoch: 1 });
const otherAccount = s => { s.disconnect(); s.state.namespace = 'c'.repeat(64); s.reconnect(); };
const askQuestion = s => {
  s.window.cc.promptSnooze = async () => ({ ok: true });
  const question = { question_id: 'question', title: 'Which day', body: 'Pick one.', producer_stream_id: LEAD.stream_id, spec_id: null,
    assistant_home: true, state: 'open', snoozed_until: null, response_mode: 'single_choice', options: [{ label: 'Monday', value: 'monday' }] };
  s.frame({ type: 'notification', notification: { notification_id: 'notice', producer: 'agent_question.v1', title: question.title,
    state: 'open', answer_to_stream_id: LEAD.stream_id, question } });
  s.$('[data-testid="next-question-row-question"]').click();
  return label => [...s.window.document.querySelectorAll('.questions-face button')].find(node => node.textContent === label)?.click();
};
const HOME_QUESTIONS = { capabilities: { thread_home_v2: true, protected_home_v1: true, home_direct_reply_v1: true } };

test('protected Home: a pending reply waits for explicit Retry after the offer returns', async t => {
  const s = await shell(t, { ...HOME_QUESTIONS, send: (_, count) => {
    if (count === 1) throw LOST();
    return { ok: true };
  } });
  s.window.cc.chatSendReceipt = async () => ({ ok: true, found: false });
  await s.reply();
  s.type('Original parent');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'indeterminate', 'held');
  s.disconnect();
  s.sessions[0].capabilities = { ...HOME_QUESTIONS.capabilities, home_direct_reply_v1: false };
  s.reconnect();
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'refused in Home');
  s.sessions[0].capabilities = { ...HOME_QUESTIONS.capabilities };
  s.inventory();
  await settle();
  assert.equal(s.left(), 1);
  (await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-retry'), 'Retry')).click();
  await eventually(() => s.sends.length === 2, 'retried');
  assert.deepEqual(s.sends.map(call => [call.stream, call.text, call.options.reply_to_message_id]),
    [[HOME, 'Original parent', LINE], [HOME, 'Original parent', LINE]]);
  assert.equal(s.rows(LEAD.stream_id).length + s.appends.length, 0);
});

test('flag: a held reply does not go out for another account and fails in the assistant chat', async t => {
  const s = await shell(t, { ...DIRECT, send: (_, count) => { if (count === 1) throw LOST(); return { ok: true }; } });
  s.window.cc.chatSendReceipt = async () => ({ ok: true, found: false });
  await s.reply();
  s.type('Account one');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'indeterminate', 'held');
  otherAccount(s);
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  await settle();
  assert.equal(s.left(), 1);
  assert.match(homeText(s), /Account one/);
});

test('a held ordinary message is replayed after the same reconnect as before', async t => {
  const s = await shell(t, { ...DIRECT, send: (_, count) => { if (count === 1) throw LOST(); return { ok: true }; } });
  s.type('Ordinary');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'indeterminate', 'held');
  otherAccount(s);
  await eventually(() => s.left() === 2, 'sent again');
  assert.equal(s.sends[1].requestId, s.sends[0].requestId);
  assert.equal(s.sends[1].options.reply_to_message_id, undefined);
});

test('flag: Retry of a failed reply sends nothing for another account', async t => {
  const s = await shell(t, { ...DIRECT, send: () => FAILED });
  await s.reply();
  s.type('Account one');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  otherAccount(s);
  await settle(); await settle();
  (await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-retry'), 'Retry')).click();
  await settle();
  assert.equal(s.left(), 1);
  assert.equal(s.rows(HOME)[0].status, 'failed');
  assert.match(homeText(s), /Account one/);
});

test('Retry of a failed ordinary message is unchanged after the same reconnect', async t => {
  const s = await shell(t, { ...DIRECT, send: (_, count) => count === 1 ? FAILED : { ok: true } });
  s.type('Ordinary');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  otherAccount(s);
  await settle(); await settle();
  (await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-retry'), 'Retry')).click();
  await eventually(() => s.left() === 2, 'sent again');
});

test('flag: a recording under a locked label is not sent and stays with Retry and discard', async t => {
  const s = await shell(t, { ...DIRECT, commit: () => ({ ok: true, server_send: true }) });
  await s.reply();
  await s.record();
  otherAccount(s);
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  await settle();
  s.$('[data-next-voice-send]').click();
  const retry = await eventually(() => s.$('[data-next-voice-retry]'), 'Retry');
  assert.equal(s.$('.next-voice-error').textContent, 'Thread reply unavailable.');
  retry.click();
  await eventually(() => s.$('[data-next-voice-retry]'), 'still the wrong account');
  assert.equal(s.commits.length + s.uploads.length + s.left(), 0);
  s.$('[data-next-voice-discard]').click();
  await settle();
  assert.equal(s.$('[data-next-voice-pending]'), null);
  assert.equal(s.commits.length + s.uploads.length + s.left(), 0);
});

test('flag: a label locked during a recording sends it only with Retry, also when the flag is back', async t => {
  const s = await shell(t, { ...DIRECT, commit: () => ({ ok: true, server_send: true }) });
  await s.reply();
  await s.record();
  s.sessions[0].capabilities = {}; s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  s.sessions[0].capabilities = { ...DIRECT.capabilities }; s.inventory();
  await settle();
  s.$('[data-next-voice-send]').click();
  const retry = await eventually(() => s.$('[data-next-voice-retry]'), 'Retry');
  assert.equal(s.commits.length, 0);
  retry.click();
  await eventually(() => s.commits.length === 1 && !s.label(), 'sent and closed');
  assert.equal(s.commits[0].send_mandate.reply_to_message_id, LINE);
});

test('an ordinary recording goes out after the same reconnect as before', async t => {
  const s = await shell(t, { ...DIRECT, commit: () => ({ ok: true, server_send: true }) });
  await s.record();
  otherAccount(s);
  await settle(); await settle();
  s.$('[data-next-voice-send]').click();
  await eventually(() => s.commits.length === 1, 'committed');
  assert.equal('reply_to_message_id' in s.commits[0].send_mandate, false);
});

// The real transport ends an upload with its connection. The first of these two
// keeps it alive on purpose, to reach the check behind it.
test('flag: a picture whose upload ends after the account changed stays with its account', async t => {
  let uploaded;
  const s = await shell(t, DIRECT);
  s.window.cc.chatUploadBlob = () => new Promise(resolve => { uploaded = resolve; });
  await s.reply();
  s.type('Account one');
  await s.picture();
  s.button('send').click();
  await eventually(() => uploaded, 'upload started');
  otherAccount(s);
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  await settle();
  uploaded({ ok: true, blob_sha: 'a'.repeat(64) }); await settle();
  assert.deepEqual([s.left(), s.rows(HOME)], [0, []]);
  assert.doesNotMatch(homeText(s), /Account one/);
  assert.equal(s.title(), 'Thread reply unavailable', 'nothing got through');
  await asAccount(s, ONE);
  assert.deepEqual(draftNow(s), ['Account one', 1]);
});

test('flag: a picture whose upload ends with the connection keeps words, picture and label', async t => {
  let lost;
  const s = await shell(t, DIRECT);
  s.window.cc.chatUploadBlob = () => new Promise((_, reject) => { lost = reject; });
  await s.reply();
  s.type('Stays here');
  await s.picture();
  s.button('send').click();
  await eventually(() => lost, 'upload started');
  lost(LOST());
  s.disconnect(); s.reconnect();
  await settle(); await settle();
  assert.equal(s.left(), 0);
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.box().value, 'Stays here');
  assert.ok(s.$('[data-pane=assistant] .composer-host .next-composer-attachment'));
});

test('flag: a question that opens the assistant closes an empty reply label', async t => {
  const s = await shell(t, HOME_QUESTIONS);
  await s.reply();
  const press = askQuestion(s);
  press('Later'); press('Open Assistant');
  await settle();
  assert.equal(s.label(), null);
  assert.match(s.box().value, /Discuss when to revisit question/);
  s.button('send').click();
  await eventually(() => s.left() === 1);
  assert.equal(s.sends[0].stream, HOME);
  assert.equal(s.sends[0].options.reply_to_message_id, undefined);
});

for (const kind of ['words', 'picture', 'recording']) test(`flag: a question changes nothing in a reply with ${kind}`, async t => {
  const s = await shell(t, HOME_QUESTIONS);
  await s.reply();
  if (kind === 'words') s.type('For the thread');
  else if (kind === 'picture') await s.picture();
  else await s.record();
  const words = s.box().value, press = askQuestion(s);
  press('Later'); press('Open Assistant');
  await settle();
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.box().value, words);
  assert.equal(s.notice(), 'Finish or cancel the thread reply first.');
  assert.equal(!!s.$('[data-pane=assistant] .composer-host .next-composer-attachment'), kind === 'picture');
  assert.equal(!!s.$('[data-next-voice-send]'), kind === 'recording');
  if (kind !== 'words') return;
  s.$('[aria-label="Cancel thread reply"]').click();
  assert.equal(s.notice(), '');
  press('Open Assistant'); // The question stayed as it was.
  await settle();
  assert.match(s.box().value, /^For the thread\n\nDiscuss when to revisit question/);
});

test('a question adds its text to an ordinary draft as before', async t => {
  const s = await shell(t, HOME_QUESTIONS);
  s.type('Draft');
  const press = askQuestion(s);
  press('Later'); press('Open Assistant');
  await settle();
  assert.match(s.box().value, /^Draft\n\nDiscuss when to revisit question/);
  assert.equal(s.notice(), '');
});

test('flag: Send without a connection keeps label and words, and the next tap after it works', async t => {
  const s = await shell(t, DIRECT);
  await s.reply();
  s.type('Waiting for the connection');
  s.disconnect();
  s.button('send').click();
  await settle();
  assert.equal(s.notice(), OFFLINE);
  let list;
  s.state.list = new Promise(resolve => { list = resolve; });
  s.reconnect();
  await settle();
  s.button('send').click();
  await settle();
  assert.equal(s.notice(), OFFLINE, 'connected, but the list is still the old one');
  assert.equal(s.rows(HOME).length + s.left(), 0);
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.box().value, 'Waiting for the connection');
  list();
  await eventually(() => !s.notice(), 'notice gone');
  await settle();
  assert.equal(s.left(), 0, 'nothing was kept for later');
  s.button('send').click();
  await eventually(() => s.left() === 1 && !s.label(), 'label closed');
  assert.equal(s.sends[0].options.reply_to_message_id, LINE);
});

// A second chat beside the assistant, showing its terminal.
async function terminalCard(s) {
  const stream_id = 'local:worker';
  s.sessions.push({ stream_id, session_generation: 'generation-worker', session_kind: 'session', title: 'Worker',
    visibility: 'default', provider: 'codex', host: 'local', session_name: 'worker', online: true });
  s.inventory();
  const question = { question_id: 'worker', title: 'Which day', body: 'Pick one.', producer_stream_id: stream_id, spec_id: null,
    state: 'open', snoozed_until: null, response_mode: 'single_choice', options: [{ label: 'Monday', value: 'monday' }] };
  s.frame({ type: 'notification', notification: { notification_id: 'worker-notice', producer: 'agent_question.v1', title: question.title,
    state: 'open', answer_to_stream_id: stream_id, question } });
  s.$('[data-testid="next-question-row-worker"]').click();
  s.$('[data-testid="next-question-heading-worker"]').click();
  await settle();
  s.$('[data-pane=chat] [aria-label=Terminal]').click();
  await settle();
  const pane = s.$('[data-pane=chat] .terminal');
  assert.ok(pane.querySelector('textarea'), 'the terminal waits for its code');
  return pane;
}

test('flag: a reply already sees the session list as not current when a card hears of the drop', async t => {
  const s = await shell(t, DIRECT);
  const pane = await terminalCard(s);
  await s.reply();
  s.type('Sent while the connection drops');
  const field = pane.querySelector('textarea'), remove = field.remove;
  const notices = [];
  // The card takes this field away the moment it hears of the drop.
  field.remove = () => { s.button('send').click(); notices.push(s.notice()); remove.call(field); };
  s.disconnect();
  assert.deepEqual(notices, [OFFLINE], 'the tap is refused at once');
  assert.match(pane.textContent, /^Connection lost\./);
  await settle();
  assert.equal(s.rows(HOME).length + s.left(), 0);
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.box().value, 'Sent while the connection drops');
  s.reconnect();
  await eventually(() => !s.notice(), 'notice gone');
  await settle();
  assert.equal(s.left(), 0, 'nothing was kept for later');
  s.button('send').click();
  await eventually(() => s.left() === 1 && !s.label(), 'label closed');
  assert.deepEqual([s.sends[0].text, s.sends[0].options.reply_to_message_id], ['Sent while the connection drops', LINE]);
});

test('flag: a reconnect asks for the account of a reply before anything else starts again', async t => {
  const steps = [];
  const noted = (create, step, method) => (...args) => {
    const control = create(...args), run = control[method];
    control[method] = frame => { if (frame?.type === '__reconnect') steps.push(step); return run(frame); };
    return control;
  };
  const s = await shell(t, { ...DIRECT, modules: {
    './questions': real => ({ ...real, createQuestions: noted(real.createQuestions, 'questions', 'assetFrame') }),
    './hosted_dashboards': real => ({ ...real, createHostedDashboards: noted(real.createHostedDashboards, 'dashboards', 'frame') }),
  } });
  const pane = await terminalCard(s);
  await s.reply();
  s.type('Mine');
  s.disconnect();
  await settle();
  const { threadScopeGet, getChatStreamState } = s.window.cc, append = pane.append;
  s.window.cc.threadScopeGet = () => { steps.push('account'); return threadScopeGet(); };
  s.window.cc.getChatStreamState = () => { steps.push('snapshot'); return getChatStreamState(); };
  pane.append = (...nodes) => { steps.push('terminal'); append.apply(pane, nodes); };
  s.reconnect();
  assert.deepEqual(steps, ['account', 'questions', 'dashboards', 'terminal', 'snapshot']);
  await settle();
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.box().value, 'Mine');
});

test('flag: Cancel takes the connection notice away', async t => {
  const s = await shell(t, DIRECT);
  await s.reply();
  s.type('Kept');
  s.disconnect();
  s.button('send').click();
  assert.equal(s.notice(), OFFLINE);
  s.$('[aria-label="Cancel thread reply"]').click();
  assert.equal(s.notice(), '');
  assert.equal(s.box().value, 'Kept');
});

test('flag: a tap without a connection leaves nothing behind for a service without the flag', async t => {
  const s = await shell(t, DIRECT);
  await s.reply();
  s.type('Waiting for the connection');
  s.disconnect();
  s.button('send').click();
  await settle();
  s.sessions[0].capabilities = {};
  s.reconnect();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  await settle(); await settle();
  assert.equal(s.rows(HOME).length + s.left(), 0);
  assert.equal(s.notice(), 'Thread unavailable. Your draft is saved.');
  assert.equal(s.box().value, 'Waiting for the connection');
});

test('Send of an ordinary message without a connection is unchanged', async t => {
  const s = await shell(t, DIRECT);
  s.type('Ordinary');
  s.disconnect();
  s.button('send').click();
  await eventually(() => s.left() === 1, 'handed to the bridge at once');
  assert.equal(s.notice(), '');
  assert.equal(s.box().value, '');
});

test('flag: a recording finished without a connection waits with Retry', async t => {
  const s = await shell(t, { ...DIRECT, commit: () => ({ ok: true, server_send: true }) });
  await s.reply();
  await s.record();
  s.disconnect();
  s.$('[data-next-voice-send]').click();
  (await eventually(() => s.$('[data-next-voice-retry]'), 'Retry')).click();
  await settle();
  assert.equal(s.notice(), OFFLINE);
  assert.equal(s.title(), 'Reply in Existing');
  assert.ok(s.$('[data-next-voice-retry]'), 'still without a connection');
  s.reconnect();
  await eventually(() => !s.notice(), 'notice gone');
  await settle();
  assert.equal(s.commits.length + s.uploads.length + s.left(), 0);
  s.$('[data-next-voice-retry]').click();
  await eventually(() => s.commits.length === 1 && !s.label(), 'sent and closed');
  assert.equal(s.commits[0].send_mandate.reply_to_message_id, LINE);
});

for (const flag of [true, false]) test(`flag: a transcript that comes without a connection waits for the list and is then ${flag ? 'sent' : 'refused'}`, async t => {
  let words;
  const s = await shell(t, { ...DIRECT, transcribe: () => new Promise(resolve => { words = resolve; }) });
  await s.reply();
  await s.voice();
  await eventually(() => words, 'transcription started');
  s.disconnect();
  words({ ok: true, text: 'spoken words' });
  await settle();
  assert.equal(s.left(), 0);
  if (!flag) s.sessions[0].capabilities = {};
  s.reconnect();
  if (flag) await eventually(() => s.left() === 1 && !s.label(), 'sent and closed');
  else await eventually(() => s.$('[data-next-voice-retry]'), 'Retry');
  await settle();
  assert.equal(s.left(), flag ? 1 : 0);
  if (flag) assert.equal(s.sends[0].options.reply_to_message_id, LINE);
});

for (const flag of [true, false]) test(`flag: Retry while the daemon is away waits for its new list and is then ${flag ? 'sent once' : 'refused'}`, async t => {
  const s = await shell(t, { ...DIRECT, send: (_, count) => count === 1 ? FAILED : { ok: true } });
  await s.reply();
  s.type('Again');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  s.daemonAway();
  (await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-retry'), 'Retry')).click();
  await settle();
  assert.equal(s.left(), 1, 'nothing leaves without the daemon');
  if (!flag) s.sessions[0].capabilities = {};
  const list = s.daemonBack();
  await settle();
  assert.equal(s.left(), 1, 'nothing leaves on the old list');
  list();
  if (flag) await eventually(() => s.left() === 2, 'sent');
  else await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  await settle();
  assert.equal(s.left(), flag ? 2 : 1);
  assert.match(homeText(s), /Again/);
  if (flag) assert.equal(s.sends[1].options.reply_to_message_id, LINE);
});

test('an ordinary Retry while the daemon is away goes out at once and again with its reconnect, as before', async t => {
  const s = await shell(t, { ...DIRECT, send: (_, count) => count === 1 ? FAILED : { ok: true } });
  s.type('Ordinary');
  s.button('send').click();
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  s.daemonAway();
  (await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-retry'), 'Retry')).click();
  await eventually(() => s.left() === 2, 'handed to the bridge at once');
  const list = s.daemonBack();
  await eventually(() => s.left() === 3, 'replayed before the new list');
  list();
  await settle();
  assert.equal(s.left(), 3);
  assert.equal(s.sends[2].requestId, s.sends[1].requestId);
});

test('native: a Retry in a thread chat whose check spans a daemon reconnect fails, as before', async t => {
  const s = await shell(t, { send: (_, count) => count === 1 ? FAILED : { ok: true } });
  await s.reply();
  s.type('For the lead');
  s.button('send').click();
  await eventually(() => s.rows(LEAD.stream_id)[0]?.status === 'failed', 'failed row');
  await settle();
  const show = s.window.cc.threadShow;
  let checked;
  const held = new Promise(resolve => { checked = resolve; });
  s.window.cc.threadShow = async (...args) => { await held; return show(...args); };
  assert.ok(s.store.retryOptimisticSend(s.rows(LEAD.stream_id)[0].optimistic_id));
  await settle();
  s.daemonBack()();
  checked();
  await eventually(() => s.rows(LEAD.stream_id)[0]?.status === 'failed', 'failed again');
  await settle();
  assert.equal(s.left(), 1);
});

test('thread colours and lane groups stay as they are through a daemon reconnect', async t => {
  const s = await shell(t, DIRECT);
  const threads = s.window.cc.threadList;
  s.window.cc.threadList = async (...args) => {
    const list = await threads(...args);
    return { ...list, threads: list.threads.map(row => ({ ...row, filing: { ...row.filing, home_lane: 'lane-a', color_key: 'cyan', sequence: 1 } })) };
  };
  s.state.lanes = [{ lane_id: 'lane-a', title: 'Lane A', state: 'active' }];
  s.daemonBack()();
  s.$('[aria-label=Threads]').click();
  await eventually(() => list(s), 'thread list');
  s.$('.threads-tabs button:last-child').click();
  await settle();
  const shown = () => ({ groups: [...s.window.document.querySelectorAll('.threads-group-name')].map(node => node.textContent),
    colours: [...s.window.document.querySelectorAll('.popover [data-hue]')].map(node => node.dataset.hue) });
  const before = shown();
  assert.ok(before.groups.includes('Lane A') && before.colours.includes('cyan'), JSON.stringify(before));
  const back = s.daemonBack();
  assert.deepEqual(shown(), before, 'at once');
  await settle();
  assert.deepEqual(shown(), before, 'until the new list');
  back();
  await settle();
  assert.deepEqual(shown(), before, 'and after it');
});

test('flag: a daemon that is back without its new list lets no reply out', async t => {
  const s = await shell(t, DIRECT);
  await s.reply();
  s.type('On the new list');
  // After a short restart the page only learns that the daemon is back.
  const list = s.daemonBack();
  s.button('send').click();
  await settle();
  assert.equal(s.left(), 0);
  assert.equal(s.notice(), OFFLINE);
  list();
  await settle();
  assert.equal(s.notice(), '');
  s.button('send').click();
  await eventually(() => s.left() === 1 && !s.label(), 'label closed');
});

for (const more of [false, true]) test(`flag: a locked label ${more ? 'with newer words stays' : 'closes'} once its message got through`, async t => {
  let words;
  const s = await shell(t, { ...DIRECT, transcribe: () => new Promise(resolve => { words = resolve; }) });
  await s.reply();
  await s.voice();
  await eventually(() => words, 'transcription started');
  s.sessions[0].capabilities = {}; s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  words({ ok: true, text: 'spoken words' });
  await eventually(() => s.$('[data-next-voice-retry]'), 'Retry');
  s.sessions[0].capabilities = { ...DIRECT.capabilities }; s.inventory();
  await settle();
  assert.equal(s.title(), 'Thread reply unavailable', 'the flag alone does not open it again');
  if (more) s.type('Newer');
  s.$('[data-next-voice-retry]').click();
  await eventually(() => s.left() === 1, 'sent');
  await settle();
  assert.equal(s.sends[0].options.reply_to_message_id, LINE);
  assert.equal(!!s.label(), more);
  assert.equal(s.box().value, more ? 'Newer' : '');
});

test('flag: a locked label stays while its message failed and closes when Retry gets it through', async t => {
  let uploaded;
  const s = await shell(t, DIRECT);
  s.window.cc.chatUploadBlob = () => new Promise(resolve => { uploaded = resolve; });
  await s.reply();
  await s.picture();
  s.button('send').click();
  await eventually(() => uploaded, 'upload started');
  s.sessions[0].capabilities = {}; s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  uploaded({ ok: true, blob_sha: 'a'.repeat(64) });
  await eventually(() => s.rows(HOME)[0]?.status === 'failed', 'failed row');
  await settle();
  assert.ok(s.label());
  s.sessions[0].capabilities = { ...DIRECT.capabilities }; s.inventory();
  await settle();
  (await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-retry'), 'Retry')).click();
  await eventually(() => s.left() === 1 && !s.label(), 'label closed');
  assert.equal(s.sends[0].options.reply_to_message_id, LINE);
});

test('flag: a discarded message does not close its locked label', async t => {
  let uploaded;
  const s = await shell(t, DIRECT);
  s.window.cc.chatUploadBlob = () => new Promise(resolve => { uploaded = resolve; });
  await s.reply();
  await s.picture();
  s.button('send').click();
  await eventually(() => uploaded, 'upload started');
  s.sessions[0].capabilities = {}; s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  uploaded({ ok: true, blob_sha: 'a'.repeat(64) });
  (await eventually(() => s.$('[data-pane=assistant] .slot-chat-send-discard'), 'discard')).click();
  await settle();
  assert.equal(s.rows(HOME).length, 0);
  assert.equal(s.title(), 'Thread reply unavailable');
});

// On a phone-wide page the assistant chat leaves when another page opens.
async function narrow(s) {
  s.window.innerWidth = 390;
  s.window.dispatchEvent(new s.window.Event('resize'));
  if (s.$(s.pane).hidden) await back(s);
}
async function leave(s) {
  s.$('.rail [aria-label="Atlas"]').click();
  await eventually(() => s.$(s.pane).hidden, 'assistant chat hidden');
}
async function back(s) {
  s.$('.rail .brand').click();
  await eventually(() => !s.$(s.pane).hidden, 'assistant chat visible');
}
async function tapReply(s, thread = THREAD) {
  (await eventually(() => s.$(`[data-assistant-thread-reply="${thread}"]`), 'Reply control')).click();
  await settle();
}
const RECORDING = 'Send or discard the recording first.';
const failsOnce = () => { let count = 0; return () => { if (!count++) throw new Error('refused'); return { ok: true, server_send: true }; }; };

test('flag: a reply recording held without a connection is still there after leaving the assistant chat', async t => {
  const s = await shell(t, { ...DIRECT, commit: () => ({ ok: true, server_send: true }) });
  await narrow(s);
  await s.reply();
  await s.record();
  s.disconnect();
  s.$('[data-next-voice-send]').click();
  await eventually(() => s.$('[data-next-voice-retry]'), 'held');
  await leave(s); await back(s);
  assert.ok(s.$('[data-next-voice-retry]') && s.$('[data-next-voice-discard]'));
  assert.equal(s.title(), 'Reply in Existing');
  s.reconnect();
  await eventually(() => !s.notice(), 'connected again');
  await settle();
  assert.equal(s.commits.length + s.uploads.length + s.left(), 0);
  s.$('[data-next-voice-retry]').click();
  await eventually(() => s.commits.length === 1 && !s.label(), 'sent and closed');
  await settle();
  assert.equal(s.commits[0].send_mandate.reply_to_message_id, LINE);
  assert.equal(s.commits.length + s.uploads.length, 2, 'one commit, one upload');
});

test('a failed ordinary recording is still there after leaving the assistant chat and Retry sends it once', async t => {
  const s = await shell(t, { commit: failsOnce() });
  await narrow(s);
  await s.voice();
  await eventually(() => s.$('[data-next-voice-retry]'), 'Retry');
  await leave(s); await back(s);
  assert.ok(s.$('[data-next-voice-retry]') && s.$('[data-next-voice-discard]'));
  s.$('[data-next-voice-retry]').click();
  await eventually(() => !s.$('[data-next-voice-pending]'), 'sent');
  await settle();
  assert.equal(s.commits.length, 2);
  assert.equal(s.commits[1].voice_operation.operation_id, s.commits[0].voice_operation.operation_id);
  assert.equal(s.uploads.length, 1);
  assert.equal(s.left(), 0);
});

for (const kind of ['ordinary', 'flag', 'native', 'record']) test(`${kind}: a recording on its way goes out once while the assistant chat is left`, async t => {
  let words;
  const s = await shell(t, { ...(kind === 'flag' && DIRECT), ...(ROUTES.includes(kind) && { route: kind }),
    transcribe: () => new Promise(resolve => { words = resolve; }) });
  await narrow(s);
  if (kind !== 'ordinary') await s.reply();
  await s.voice();
  await eventually(() => words, 'transcription started');
  await leave(s);
  words({ ok: true, text: 'spoken words' });
  await eventually(() => s.left() === 1, 'sent');
  await settle();
  await back(s);
  await settle();
  assert.equal(s.left(), 1);
  assert.equal(s.$('[data-next-voice-pending]'), null, 'no bubble behind');
  assert.equal(s.label(), null);
  if (kind === 'flag') assert.equal(s.sends[0].options.reply_to_message_id, LINE);
  if (kind === 'ordinary') assert.equal(s.sends[0].options.reply_to_message_id, undefined);
  if (kind === 'native') assert.equal(s.sends[0].stream, LEAD.stream_id);
});

test('a recording that is being saved when the assistant chat is left goes out once', async t => {
  let saved;
  const s = await shell(t, { commit: () => ({ ok: true, server_send: true }) });
  s.window.AudioContext = class extends s.window.AudioContext { close = () => new Promise(resolve => { saved = resolve; }); };
  await narrow(s);
  await s.voice();
  await eventually(() => saved, 'saving');
  await leave(s);
  saved();
  await eventually(() => s.commits.length === 1, 'sent');
  await settle();
  await back(s);
  assert.equal(s.commits.length + s.uploads.length, 2, 'one commit, one upload');
  assert.equal(s.$('[data-next-voice-pending]'), null);
});

test('a running recording still ends when the assistant chat is left and frees the microphone', async t => {
  const s = await shell(t, { commit: () => ({ ok: true, server_send: true }) });
  let stopped = 0;
  s.window.navigator.mediaDevices.getUserMedia = async () => ({ getTracks: () => [{ readyState: 'live', stop() { stopped++; } }] });
  await narrow(s);
  await s.record();
  await leave(s);
  await eventually(() => stopped === 1, 'microphone free');
  await back(s);
  assert.equal(s.$('[data-next-voice-send]') || s.$('[data-next-voice-pending]'), null);
  await s.voice();
  await eventually(() => s.commits.length === 1, 'the next recording works');
  assert.equal(stopped, 2);
});

test('flag: Reply on another line while the flag is gone keeps a held reply recording', async t => {
  const s = await shell(t, { ...DIRECT, commit: () => ({ ok: true, server_send: true }) });
  await s.reply();
  await s.record();
  s.sessions[0].capabilities = {}; s.inventory();
  await eventually(() => s.title() === 'Thread reply unavailable', 'locked label');
  s.$('[data-next-voice-send]').click();
  await eventually(() => s.$('[data-next-voice-retry]'), 'held');
  await settle();
  await tapReply(s, OTHER);
  assert.equal(s.notice(), RECORDING);
  assert.equal(s.title(), 'Thread reply unavailable', 'no new label');
  assert.ok(s.$('[data-next-voice-retry]'));
  s.sessions[0].capabilities = { ...DIRECT.capabilities }; s.inventory();
  await settle();
  assert.equal(s.commits.length + s.uploads.length + s.left(), 0);
  s.$('[data-next-voice-retry]').click();
  await eventually(() => s.commits.length === 1 && !s.label(), 'sent and closed');
  await settle();
  assert.equal(s.commits[0].send_mandate.reply_to_message_id, LINE);
  assert.equal(s.commits.length + s.uploads.length, 2, 'one commit, one upload');
  assert.equal(s.notice(), '');
});

for (const way of ['Retry', 'discard']) test(`Reply on a line keeps a failed ordinary recording, after ${way} it works`, async t => {
  const s = await shell(t, { commit: failsOnce() });
  await s.voice();
  await eventually(() => s.$('[data-next-voice-retry]'), 'failed');
  await settle();
  let lookups = 0;
  const show = s.window.cc.threadShow;
  s.window.cc.threadShow = async (...args) => { lookups++; return show(...args); };
  await tapReply(s);
  assert.equal(lookups, 0, 'refused at the tap');
  assert.equal(s.label(), null);
  assert.equal(s.notice(), RECORDING);
  assert.ok(s.$('[data-next-voice-retry]') && s.$('[data-next-voice-discard]'));
  s.$(way === 'Retry' ? '[data-next-voice-retry]' : '[data-next-voice-discard]').click();
  await eventually(() => !s.$('[data-next-voice-pending]'), 'bubble gone');
  await settle();
  assert.equal(s.commits.length, way === 'Retry' ? 2 : 1);
  assert.equal(s.uploads.length, way === 'Retry' ? 1 : 0);
  await s.reply();
  assert.equal(s.title(), 'Reply in Existing');
  assert.equal(s.notice(), '');
});

test('Reply on a line keeps a running ordinary recording', async t => {
  const s = await shell(t, { commit: () => ({ ok: true, server_send: true }) });
  await s.record();
  await tapReply(s);
  assert.equal(s.label(), null);
  assert.equal(s.notice(), RECORDING);
  s.$('[data-next-voice-send]').click();
  await eventually(() => s.commits.length === 1, 'sent');
});

test('a recording started while Reply looks the thread up is not lost', async t => {
  const s = await shell(t, { commit: () => ({ ok: true, server_send: true }) });
  const show = s.window.cc.threadShow;
  let found, asked;
  const lookup = new Promise(resolve => { found = resolve; });
  s.window.cc.threadShow = async (...args) => { asked = true; await lookup; return show(...args); };
  await tapReply(s);
  await eventually(() => asked, 'lookup');
  await s.record();
  found();
  await eventually(() => s.notice() === RECORDING, 'notice');
  await settle();
  assert.equal(s.label(), null);
  s.$('[data-next-voice-send]').click();
  await eventually(() => s.commits.length === 1, 'sent');
});

for (const route of ['native', 'record']) test(`${route}: Reply on another line keeps the recording of the open reply`, async t => {
  let words;
  const s = await shell(t, { route, transcribe: () => new Promise(resolve => { words = resolve; }) });
  await s.reply();
  await s.record();
  await tapReply(s, OTHER);
  assert.equal(s.title(), 'Reply in Existing', 'running');
  assert.equal(s.notice(), RECORDING);
  s.$('[data-next-voice-send]').click();
  await eventually(() => words, 'transcription started');
  await tapReply(s, OTHER);
  assert.equal(s.title(), 'Reply in Existing', 'on its way');
  words({ ok: true, text: 'spoken words' });
  await eventually(() => s.left() === 1 && !s.label(), 'sent and closed');
  await s.reply(OTHER);
  assert.equal(s.title(), 'Reply in Second');
});

const page = s => { const node = s.$('.threads-detail'); return !!node && !node.closest('[hidden]'); };
const list = s => !s.$('.popover').hidden && !!s.$('.popover .threads-row');

test('a tap on a thread label opens that thread and it stays open', async t => {
  const s = await shell(t, { route: 'record' });
  const tap = async thread => {
    s.$(`[data-assistant-thread-open="${thread}"]`).click();
    await settle();
    assert.ok(page(s), 'thread page');
    return s.$('.threads-detail .next-chat-title').textContent;
  };
  assert.equal(await tap(THREAD), 'Existing');
  assert.equal(await tap(OTHER), 'Second');
});

test('the Open Threads button of a question opens the list and it stays open', async t => {
  const s = await shell(t, { capabilities: { thread_home_v2: true } });
  s.window.cc.promptSnooze = async () => ({ ok: true });
  const question = { question_id: 'question', title: 'Which day', body: 'Pick one.', producer_stream_id: LEAD.stream_id, spec_id: null,
    state: 'open', snoozed_until: null, response_mode: 'single_choice', options: [{ label: 'Monday', value: 'monday' }] };
  s.frame({ type: 'notification', notification: { notification_id: 'notice', producer: 'agent_question.v1', title: question.title,
    state: 'open', answer_to_stream_id: LEAD.stream_id, question } });
  s.$('[data-testid="next-question-row-question"]').click();
  const press = label => [...s.window.document.querySelectorAll('.questions-face button')].find(node => node.textContent === label).click();
  press('Later'); press('Open Threads');
  await eventually(() => list(s), 'thread list');
  await settle();
  assert.ok(list(s));
});

test('the thread list still closes with a click outside, its own button and Escape', async t => {
  const s = await shell(t, { route: 'record' });
  const button = s.$('[aria-label=Threads]');
  const open = async () => { button.click(); await eventually(() => list(s), 'thread list'); };
  await open();
  s.$('.stage').click();
  assert.equal(s.$('.popover').hidden, true, 'a click outside');
  await open();
  button.click();
  assert.equal(s.$('.popover').hidden, true, 'its own button');
  await open();
  s.$('.popover .threads-row').dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(s.$('.popover').hidden, true, 'Escape');
  // A list opened by a tap elsewhere follows the same rule from the next click on.
  s.$(`[data-assistant-thread-open="${THREAD}"]`).click();
  s.$('.stage').click();
  assert.equal(s.$('.popover').hidden, true, 'a click outside after a tap on a label');
});

// An unsent draft of the assistant chat belongs to the account that wrote it.
const ONE = 'a'.repeat(64), TWO = 'c'.repeat(64);
const asAccount = async (s, namespace) => { s.disconnect(); s.state.namespace = namespace; s.reconnect(); await settle(); await settle(); };
const draftNow = s => [s.box().value, s.window.document.querySelectorAll('[data-pane=assistant] .composer-host .next-composer-attachment').length];

test('unsent words and pictures leave the box with their account and are back with it', async t => {
  const s = await shell(t);
  s.type('Words of one'); await s.picture();
  await asAccount(s, ONE);
  assert.deepEqual(draftNow(s), ['Words of one', 1], 'the same account keeps its draft');
  await asAccount(s, TWO);
  assert.deepEqual(draftNow(s), ['', 0]);
  s.type('Words of two');
  await asAccount(s, ONE);
  assert.deepEqual(draftNow(s), ['Words of one', 1]);
  s.button('send').click();
  await eventually(() => s.left() === 1, 'the message');
  assert.deepEqual([s.sends[0].text, s.sends[0].attachments.length], ['Words of one', 1]);
  await asAccount(s, TWO);
  assert.deepEqual(draftNow(s), ['Words of two', 0]);
});

test('another account on the same connection takes over within half a minute, without any pong', async t => {
  const s = await shell(t);
  s.type('Words of one');
  s.state.namespace = TWO; s.halfMinute(); await settle();
  assert.deepEqual(draftNow(s), ['', 0]);
});

test('a page that starts before its connection is open knows the first account by itself', async t => {
  const s = await shell(t, { connecting: true });
  s.type('Words of one');
  await asAccount(s, TWO);
  assert.deepEqual(draftNow(s), ['', 0], 'they are not taken for words of the second account');
  await asAccount(s, ONE);
  assert.deepEqual(draftNow(s), ['Words of one', 0]);
});

test('a reply to a thread is refused as soon as the page knows another account', async t => {
  const s = await shell(t);
  await s.reply();
  s.type('Reply of one');
  s.state.namespace = TWO; s.halfMinute(); await settle();
  assert.equal(s.title(), 'Thread reply unavailable');
  assert.deepEqual([...s.window.document.querySelectorAll('textarea')].filter(node => node.value), []);
});

// Known limit: the panel notices with its own reading of the thread, every five seconds.
for (const first of [false, true]) {
  test(`${first ? 'a first message' : 'an open thread'} leaves the page with its account by itself`, async t => {
    const s = await shell(t, { route: 'record' }), list = s.window.cc.threadList;
    const written = () => [...s.window.document.querySelectorAll('textarea')].map(node => node.value).filter(Boolean);
    s.window.cc.threadList = async (...args) => ({ ...await list(...args), start_protocol: 'composite_v2', media_protocol: 'thread_media_v1' });
    s.state.fast = true;
    s.$(`[data-assistant-thread-open="${THREAD}"]`).click();
    let box = await eventually(() => s.$('.threads-detail [data-next-message]'), 'thread box');
    if (first) {
      (await eventually(() => s.$('[aria-label="New linked thread"]'), 'link')).click();
      box = await eventually(() => s.$('[aria-label="First message"]'), 'first message');
    }
    box.value = 'Private words'; box.dispatchEvent(new s.window.Event('input', { bubbles: true })); await settle();
    assert.deepEqual(written(), ['Private words']);
    s.state.namespace = TWO;
    await eventually(() => !written().length, 'the words of the first account are gone');
  });
}

test('no answer about the account changes nothing in the box', async t => {
  const s = await shell(t), ask = s.window.cc.threadScopeGet;
  s.type('Words of one');
  s.window.cc.threadScopeGet = async () => null;
  await asAccount(s, TWO);
  s.type('Words of one, longer');
  s.window.cc.threadScopeGet = async () => { throw new Error('timeout'); };
  s.halfMinute(); await settle();
  assert.deepEqual(draftNow(s), ['Words of one, longer', 0]);
  s.window.cc.threadScopeGet = ask;
  s.halfMinute(); await settle();
  assert.deepEqual(draftNow(s), ['', 0], 'the answer came');
  await asAccount(s, ONE);
  assert.deepEqual(draftNow(s), ['Words of one, longer', 0]);
});

test('the first account takes over the words and a picture that is still being read', async t => {
  let read;
  const s = await shell(t, { firstAccount: null });
  s.window.Image = class { set src(_) { this.naturalWidth = 3; this.naturalHeight = 2; read = () => this.onload(); } };
  s.type('Early words');
  const input = s.button('file-input');
  Object.defineProperty(input, 'files', { configurable: true, value: [new s.window.File(['bytes'], 'note.png', { type: 'image/png' })] });
  input.dispatchEvent(new s.window.Event('change', { bubbles: true }));
  await eventually(() => read, 'the picture is being read');
  s.state.namespace = ONE; s.halfMinute(); await settle();
  assert.equal(s.box().value, 'Early words');
  await asAccount(s, TWO);
  read(); await settle();
  assert.deepEqual(draftNow(s), ['', 0]);
  await asAccount(s, ONE);
  assert.deepEqual(draftNow(s), ['Early words', 1]);
});

test('a message whose upload ends under another account is not sent and stays with its own', async t => {
  let uploaded;
  const s = await shell(t);
  s.window.cc.chatUploadBlob = () => new Promise(resolve => { uploaded = resolve; });
  s.type('Words of one'); await s.picture();
  s.button('send').click();
  await eventually(() => uploaded, 'upload started');
  await asAccount(s, TWO);
  const alert = () => s.$('[data-pane=assistant] .composer-host [role=alert]').textContent;
  s.type('Words of two'); s.button('send').click();
  await eventually(() => s.left() === 1, 'the message of the second account, beside the held upload');
  s.type('More of two');
  uploaded({ ok: true, blob_sha: 'a'.repeat(64) }); await settle();
  assert.deepEqual([s.sends.map(call => call.text), draftNow(s), alert()], [['Words of two'], ['More of two', 0], '']);
  await asAccount(s, ONE);
  assert.deepEqual([draftNow(s), alert()], [['Words of one', 1], 'The account changed. Check your message and send again.']);
});

test('a second picture is not uploaded once the page knows another account', async t => {
  const waiting = [];
  const s = await shell(t);
  s.window.cc.chatUploadBlob = () => new Promise(resolve => { waiting.push(() => resolve({ ok: true, blob_sha: 'a'.repeat(64) })); });
  s.type('Words of one'); await s.picture(); await s.picture(); await settle();
  assert.deepEqual(draftNow(s), ['Words of one', 2]);
  s.button('send').click();
  await eventually(() => waiting.length, 'first upload');
  await asAccount(s, TWO);
  waiting[0](); await settle();
  assert.equal(waiting.length, 1);
  await asAccount(s, ONE); await settle();
  assert.deepEqual([s.left(), draftNow(s)], [0, ['Words of one', 2]]);
});

test('the end of an upload of the first account does not end the one of the second', async t => {
  const waiting = [];
  const s = await shell(t), state = () => [s.$('[data-pane=assistant] .composer-host [data-next-upload]').hidden, s.button('send').disabled];
  s.window.cc.chatUploadBlob = () => new Promise(resolve => { waiting.push(() => resolve({ ok: true, blob_sha: 'a'.repeat(64) })); });
  const send = async words => { s.type(words); await s.picture(); s.button('send').click(); await settle(); };
  await send('Words of one'); await asAccount(s, TWO); await send('Words of two');
  assert.deepEqual([waiting.length, state()], [2, [false, true]]);
  waiting[0](); await settle();
  assert.deepEqual(state(), [false, true]);
  waiting[1]();
  await eventually(() => s.left() === 1, 'the message of the second account');
  assert.equal(s.sends[0].text, 'Words of two');
});

test('flag: a reply whose upload ends under another account stays with its own account', async t => {
  let uploaded;
  const s = await shell(t, DIRECT);
  s.window.cc.chatUploadBlob = () => new Promise(resolve => { uploaded = resolve; });
  await s.reply();
  s.type('Reply of one'); await s.picture();
  s.button('send').click();
  await eventually(() => uploaded, 'upload started');
  await asAccount(s, TWO);
  s.type('Words of two');
  uploaded({ ok: true, blob_sha: 'a'.repeat(64) }); await settle();
  assert.deepEqual([s.left(), s.rows(HOME), draftNow(s)], [0, [], ['Words of two', 0]], 'nothing of the first account in the chat');
  await asAccount(s, ONE);
  const alert = s.$('[data-pane=assistant] .composer-host [role=alert]').textContent;
  assert.deepEqual([draftNow(s), alert], [['Reply of one', 1], 'The account changed. Check your message and send again.']);
  s.button('send').click(); await settle();
  assert.deepEqual([s.left(), s.title()], [0, 'Thread reply unavailable'], 'Send waits until the label is closed');
  s.window.cc.chatUploadBlob = async () => ({ ok: true, blob_sha: 'a'.repeat(64) });
  s.$('[aria-label="Cancel thread reply"]').click(); await settle();
  s.button('send').click();
  await eventually(() => s.left() === 1, 'sent as an ordinary message');
  assert.equal(s.sends[0].options.reply_to_message_id, undefined);
});

const exchangeTime = n => new Date(Date.UTC(2026, 11, 23, 7, 1, n)).toISOString();
const exchangeRow = (n, text, fields = {}, template = wire.timeline.entries[5]) => ({
  ...template, happened_at: exchangeTime(n), subject_id: 'home-' + n,
  opening_words: text, text, ...fields,
});
const linkedInput = exchangeRow(2, 'Which colour?', {
  voice: { duration_s: 7 }, attachments: [{ key: 'b'.repeat(64), mime: 'image/png' }],
}, wire.timeline.entries[4]);
const linkedAnswer = exchangeRow(5, 'Navy.', { author: LEAD.stream_id });
const chatPane = '[data-pane=chat]';
const nativeTranscript = s => s.$(chatPane + ' .thread-inner');
const chatWords = s => [...nativeTranscript(s).querySelectorAll('.slot-chat-message-copy')].map(node => node.dataset.copyText);

async function openExchange(t, timeline) {
  const s = await shell(t);
  // Drive the existing panel poll, without waiting five seconds or speeding up unrelated timers.
  const later = s.window.setTimeout, polls = [];
  s.window.setTimeout = (fn, ms, ...args) => {
    if (ms !== 5000) return later(fn, ms, ...args);
    polls.push(fn);
    return -polls.length;
  };
  s.poll = async () => { for (const run of polls.splice(0)) await run(); await settle(); };
  s.window.cc.chatFetchBlob = async () => ({ ok: true, content_b64: 'YWJj' });
  s.window.cc.threadTimeline = async (_, id, after) => {
    const entries = id === THREAD ? timeline(after?.[1]) : [];
    const last = entries.at(-1);
    return { ...wire.timeline, entries, has_more: !!last && timeline(last.subject_id).length > 0, next_key: last
      ? [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] : null };
  };
  s.$(`[data-assistant-thread-open="${THREAD}"]`).click();
  await eventually(() => nativeTranscript(s)?.dataset.streamId === LEAD.stream_id, 'registered chat');
  await settle();
  return s;
}

test('registered chat interleaves Home messages, acknowledgments and finals once and still sends to the lead', async t => {
  const ack = exchangeRow(3, 'Checking.', { author: 'local:desk' });
  const rows = [linkedAnswer, ack, linkedInput,
    exchangeRow(1, 'Unavailable', { source_missing: true }),
    exchangeRow(0, 'Other stream', { subject_stream: 'assistant:other' }), ...wire.timeline.entries.slice(0, 2)];
  const s = await openExchange(t, after => after ? [] : rows);
  const event = (n, kind, text, extra) => ({ stream_id: LEAD.stream_id, daemon_seq: n + 10, kind, text,
    provider: 'codex', timestamp: exchangeTime(n), ...extra });
  s.frame({ type: 'stream_events', stream_id: LEAD.stream_id, events: [
    event(1, 'USER', 'Which colour?'),
    event(2, 'USER', 'Which colour?', { message_envelope: { kind: 'notice_marker', id: 'notice-1', schema_version: 1 } }),
    event(3, 'TELL', 'Which colour?', { raw: { sender: 'daemon', peer_payload: 'Which colour?' } }),
    event(4, 'ASSIST_TEXT', 'Native update.'),
  ] });
  await settle();
  const expected = ['Which colour?', 'Which colour?', 'Checking.', 'Native update.', 'Navy.'];
  assert.deepEqual(chatWords(s), expected, 'same words from another source stay visible');
  const transcript = nativeTranscript(s);
  assert.equal(transcript.querySelectorAll('.slot-chat-voice-caption').length, 1);
  assert.equal(transcript.querySelectorAll('[data-attachment-key]').length, 1);
  assert.deepEqual([...transcript.querySelectorAll('[data-home-exchange]')].map(node => node.dataset.homeExchange),
    ['operator', 'local:desk', LEAD.stream_id]);
  assert.equal(transcript.querySelector('[data-home-exchange] button[data-reply-message-id], [data-home-exchange] [data-assistant-thread-reply]'), null);
  const detail = s.store.selectSessionDetail(LEAD.stream_id, { visibleCount: 'all', includeDraft: false });
  assert.deepEqual(Array.from(detail.transcriptItems, item => item.text), ['Which colour?', 'Native update.']);
  const keys = () => [...transcript.querySelectorAll('[data-transcript-key]')].map(row => row.dataset.transcriptKey);
  const before = keys();
  assert.equal(new Set(before).size, expected.length);
  await s.poll();
  assert.deepEqual(keys(), before);
  assert.deepEqual(chatWords(s), expected);
  rows.length = 0;
  await s.poll();
  assert.deepEqual(chatWords(s), ['Which colour?', 'Native update.'], 'lead notices stay hidden after withdrawal');
  assert.equal(s.left(), 0);
  assert.doesNotMatch(homeText(s), /Native update/);
  const box = s.$(chatPane + ' [data-next-message]');
  box.value = 'Keep this local'; box.dispatchEvent(new s.window.Event('input', { bubbles: true }));
  s.$(chatPane + ' [data-next-send]').click();
  await eventually(() => s.left(), 'native send');
  assert.deepEqual(s.sends.map(call => [call.stream, call.text]), [[LEAD.stream_id, 'Keep this local']]);
  assert.equal(s.appends.length, 0);
});

test('registered chat pages Home history and removes a selected correction and its open picture', async t => {
  let linked = true;
  const recent = exchangeRow(8, 'Later answer.');
  const s = await openExchange(t, after => !after ? [recent] : linked && after === recent.subject_id ? [linkedAnswer, linkedInput] : []);
  const transcript = nativeTranscript(s);
  const earlier = transcript.querySelector('.next-history-earlier');
  assert.ok(earlier, 'the scoped timeline has an earlier page even when the native chat is exhausted');
  earlier.click(); await settle();
  assert.deepEqual(chatWords(s), ['Which colour?', 'Navy.', 'Later answer.']);
  transcript.querySelector('.slot-chat-media-button').click();
  await eventually(() => !s.$('.picture-card').hidden, 'linked picture');
  const range = s.window.document.createRange();
  range.selectNodeContents(transcript.querySelector('.slot-chat-user-bubble'));
  s.window.getSelection().addRange(range);
  linked = false;
  await s.poll();
  assert.deepEqual(chatWords(s), ['Later answer.']);
  assert.doesNotMatch(transcript.dataset.rendered, /Which colour|Navy/);
  assert.equal(s.$('.picture-card').hidden, true);
});

test('registered chat drops a withdrawn exchange on reconnect and clears a denied timeline', async t => {
  let rows = [linkedAnswer, linkedInput];
  const s = await openExchange(t, after => after ? [] : rows);
  assert.deepEqual(chatWords(s), ['Which colour?', 'Navy.']);
  rows = [exchangeRow(6, 'Desk response.')];
  s.disconnect(); s.reconnect();
  await eventually(() => nativeTranscript(s)?.textContent.includes('Desk response.'), 'new scoped timeline');
  assert.deepEqual(chatWords(s), ['Desk response.']);
  s.window.cc.threadTimeline = async () => ({ type: 'thread_ledger.error', error_code: 'thread_unavailable' });
  await s.poll();
  assert.doesNotMatch(s.window.document.body.textContent, /Desk response/);
  assert.equal(s.left(), 0);
});

test('registered chat covers the native time boundary and preserves the reading position on a foreground correction', async t => {
  const tied = exchangeRow(2, 'Second at the boundary.', { subject_id: 'home-2b' });
  const pages = new Map([[undefined, [linkedAnswer]], ['home-5', [linkedInput]], ['home-2', [tied]]]);
  const s = await openExchange(t, after => pages.get(after) || []);
  const native = Array.from({ length: 7 }, (_, i) => ({ stream_id: LEAD.stream_id, daemon_seq: 21 + i, provider: 'codex',
    timestamp: exchangeTime(i + 2), kind: 'USER', text: 'Native ' + i }));
  s.frame({ type: 'stream_events', stream_id: LEAD.stream_id, events: native });
  await settle();
  assert.deepEqual(chatWords(s).slice(0, 4), ['Native 0', 'Which colour?', 'Second at the boundary.', 'Native 1']);
  const transcript = nativeTranscript(s), body = transcript.parentElement;
  const rows = () => [...transcript.querySelectorAll('[data-transcript-key]')];
  const rect = top => ({ top, bottom: top + 100, width: 400, height: 100 });
  body.getBoundingClientRect = () => rect(0);
  Object.defineProperties(body, { clientHeight: { value: 100 }, scrollHeight: { get: () => rows().length * 100 } });
  for (const row of rows()) row.getBoundingClientRect = () => rect(rows().indexOf(row) * 100 - body.scrollTop);
  const scroll = top => { body.scrollTop = top; body.dispatchEvent(new s.window.Event('scroll')); };
  scroll(body.scrollHeight - 100); scroll(300);
  const anchor = rows()[3].dataset.transcriptKey;
  pages.clear();
  s.window.dispatchEvent(new s.window.Event('focus'));
  await settle();
  assert.deepEqual(chatWords(s), native.map(item => item.text));
  assert.equal(rows()[1].dataset.transcriptKey, anchor);
  assert.equal(body.scrollTop, 100);
});

test('registered chat fails closed on unsupported history and across a daemon reconnect', async t => {
  const s = await openExchange(t, after => after ? [] : [linkedAnswer, linkedInput]);
  const read = s.window.cc.threadTimeline;
  assert.deepEqual(chatWords(s), ['Which colour?', 'Navy.']);
  s.window.cc.threadTimeline = async () => ({ type: 'thread_ledger.error', error_code: 'unsupported' });
  await s.poll();
  assert.deepEqual(chatWords(s), []);
  s.window.cc.threadTimeline = read;
  await s.poll();
  assert.deepEqual(chatWords(s), ['Which colour?', 'Navy.']);
  s.daemonAway(); await settle();
  assert.doesNotMatch(s.window.document.body.textContent, /Which colour|Navy/);
  let release;
  s.window.cc.threadTimeline = () => new Promise(resolve => { release = () => resolve({ ...wire.timeline, entries: [], next_key: null }); });
  s.daemonBack()();
  await eventually(() => release, 'fresh history requested');
  assert.deepEqual(chatWords(s), []);
  release(); await settle();
  assert.deepEqual(chatWords(s), []);
});

test('each registered reader follows grouped publication membership on its own next read', async t => {
  const second = { ...linkedInput, subject_id: 'home-3', happened_at: exchangeTime(3), text: 'Another question.' };
  let rows = [linkedAnswer, second, linkedInput];
  const timeline = after => after ? [] : rows;
  const one = await openExchange(t, timeline), two = await openExchange(t, timeline);
  const all = ['Which colour?', 'Another question.', 'Navy.'];
  for (const s of [one, two]) assert.deepEqual(chatWords(s), all);
  rows = [linkedInput];
  await one.poll();
  assert.deepEqual(chatWords(one), ['Which colour?']);
  assert.deepEqual(chatWords(two), all);
  await two.poll();
  assert.deepEqual(chatWords(two), ['Which colour?']);
  two.state.namespace = TWO;
  await two.poll();
  assert.doesNotMatch(two.window.document.body.textContent, /Which colour/);
  assert.deepEqual(chatWords(one), ['Which colour?']);
  assert.equal(one.left() + two.left(), 0);
});

test('registered chat loses its linked media and words when the session generation changes', async t => {
  const s = await openExchange(t, after => after ? [] : [linkedAnswer, linkedInput]);
  const transcript = nativeTranscript(s);
  transcript.querySelector('.slot-chat-media-button').click();
  await eventually(() => !s.$('.picture-card').hidden, 'linked picture');
  s.sessions[1].session_generation = 'replacement';
  s.inventory(); await settle();
  assert.equal(s.$('.picture-card').hidden, true);
  assert.equal(s.$('.picture-image').hasAttribute('src'), false);
  assert.doesNotMatch(s.window.document.body.textContent, /Which colour|Navy/);
  assert.equal(s.left(), 0);
});
