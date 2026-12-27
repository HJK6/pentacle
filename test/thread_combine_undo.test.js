'use strict';
// Two threads are combined and separated again under the open Threads page. test_thread_combine_undo.py
// recorded the replies. The chat and question controls add invented rows to the recorded pages.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const { mountThreadPanel } = require('../renderer/next/thread_panel');
const { createThreadReadCache } = require('../renderer/next/thread_read_session');
const { createFilingFreshness } = require('../renderer/next/thread_filing');
const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const { buildCc } = require('../renderer/web_cc');
const { createThreadRpc } = require('../server/thread_rpc');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');

const recorded = path.join(__dirname, 'fixtures/thread-combine');
const namespace = 'a'.repeat(64);
const DRAFT = 'Also ask for a price.';
const settle = async () => { for (let turn = 0; turn < 30; turn++) await new Promise(resolve => setImmediate(resolve)); };

// The last recorded reply to each request, without the request's own number.
const question = ({ request_id, ...request }) => JSON.stringify(Object.keys(request).sort().map(key => [key, request[key]]));
function recording(state) {
  const asked = new Map(), replies = new Map();
  for (const line of fs.readFileSync(path.join(recorded, state, 'frames.jsonl'), 'utf8').trim().split('\n').map(JSON.parse)) {
    if (line.dir === 'in') asked.set(line.frame.request_id, line.frame);
    else if (asked.has(line.frame.request_id)) replies.set(question(asked.get(line.frame.request_id)), line.frame);
  }
  // These recordings predate has_more. Their exact empty continuation proves
  // the end of each full timeline even though its last row still has a key.
  for (const request of asked.values()) {
    if (request.type !== 'thread_ledger.timeline' || request.anchor_key || request.after_key) continue;
    const page = replies.get(question(request));
    if (page?.type !== 'thread_ledger.timeline.ok' || Object.hasOwn(page, 'has_more')) continue;
    const end = replies.get(question({ ...request, after_key: page.next_key }));
    assert.equal(end?.type, page.type);
    assert.deepEqual(end.entries, []);
    page.has_more = false;
  }
  return { replies, expected: JSON.parse(fs.readFileSync(path.join(recorded, state, 'expected.json'), 'utf8')) };
}
const { A, B, titles } = recording('before').expected;
const pages = state => recording(state).expected.pages;
const messages = [...new Set(['before', 'replaced', 'lost-retry'].flatMap(state => Object.values(pages(state)).flat()))];
const timeline = 'thread_ledger.timeline';
const show = 'thread_ledger.thread.show';
const key = row => [row.happened_at, row.subject_id, row.subject_kind, row.subject_stream];
const ordinaryWords = ['Which ink should we use?', 'Use green ink.', 'Green ink is ready.'];
const lateAnswer = 'The sample is on the way.';
function chatRow(kind, subject_id, text, time) {
  return { author: 'printer', detail: '', source_missing: false, pointer: {}, subject_stream: 'assistant:assistant',
    subject_id, subject_kind: kind, entry_kind: kind, happened_at: '2026-12-25T08:57:' + time + 'Z',
    opening_words: text, full_text: true, text };
}
function addOrdinaryRows(entries) {
  const index = entries.findIndex(row => row.happened_at < '2026-12-25T08:57:09.000000Z');
  assert.ok(index >= 0);
  const common = { author: 'printer', detail: '', source_missing: false, pointer: {} };
  entries.splice(index, 0,
    { ...common, subject_kind: 'question', entry_kind: 'question', subject_stream: '', subject_id: 'ink',
      happened_at: '2026-12-25T08:57:09.000000Z', opening_words: ordinaryWords[0] },
    chatRow('publication', 'ink-ready', ordinaryWords[2], '08.500000'),
    chatRow('operator_message', 'colour', ordinaryWords[1], '08.000000'));
}
function addLateAnswer(entries, combined) {
  const index = entries.findIndex(row => row.subject_id === 'b-2');
  assert.ok(index > 0);
  if (combined) {
    assert.equal(entries[index + 1].detail, 'merged');
    // The saved link on the operator's question names A. Neither its question
    // nor the merge event is in the two loaded pages. Only the later reply is.
    entries.splice(index + 2, 0, chatRow('operator_message', 'sample', 'Did you post the sample?', '09.490000'));
    entries.splice(index + 1, 0, chatRow('publication', 'posted', lateAnswer, '09.498000'));
  }
  entries.splice(index + 1 + Number(combined), 0, { ...chatRow('question', 'ink', ordinaryWords[0], '09.497000'), subject_stream: '' });
  entries.splice(index, 0, chatRow('operator_message', 'colour', ordinaryWords[1], '09.600000'));
}

// Cut a recorded page at an actual ledger key. Keep the recorded empty page after its last row.
function splitHistory(replies, at, after = null) {
  const first = { type: timeline, thread: B, full: true, include_milestones: true, ...(after && { after_key: after }) };
  const reply = replies.get(question(first));
  const cut = reply.entries.findIndex(row => row.subject_id === at) + 1;
  assert.ok(cut > 0 && cut < reply.entries.length);
  const cursor = key(reply.entries[cut - 1]);
  replies.set(question(first), { ...reply, entries: reply.entries.slice(0, cut), next_key: cursor, has_more: true });
  replies.set(question({ ...first, after_key: cursor }), { ...reply, entries: reply.entries.slice(cut) });
  return cursor;
}

function storeFixture() {
  const data = new Map(); let tail = Promise.resolve();
  return { data, close() {}, transact(work) {
    const next = tail.then(() => work({ get: async key => structuredClone(data.get(key)),
      put: async (key, value) => { data.set(key, structuredClone(value)); } }));
    tail = next.catch(() => {}); return next;
  } };
}
const outbox = store => createThreadOutbox({ store, scope: namespace, clientId: 'web-profile' });

// The page, its bridge and the thread routes of the Web host are real; the service behind them answers from a recording.
async function openPage(t, { state, store = storeFixture(), link, shared, split, staleHistory, ordinary, gap, source, assigned, denied, privateOverview } = {}) {
  const dom = new JSDOM('<div id="host"></div>', { runScripts: 'outside-only' }), env = dom.window, doc = env.document;
  installSharedChatView(env);
  // jsdom calls every page hidden, and a hidden one never asks for the list again.
  Object.defineProperty(doc, 'hidden', { configurable: true, value: false });
  const timers = new Map(), frames = [], unknown = [], sender = {}, connectionState = { open: true, epoch: 1 };
  let now = 0, timeouts = 0, failNext = false, holdOlder, held;
  env.setTimeout = (work, delay = 0) => { timers.set(work, now + delay); return work; };
  env.clearTimeout = work => timers.delete(work);
  let service, questions = [], account = namespace;
  const revisions = [], leads = [], refusals = [];
  function change(name, history) {
    service = recording(name);
    const first = question({ type: timeline, thread: B, full: true, include_milestones: true });
    if (history) service.replies.set(first, recording(history).replies.get(first));
    if (assigned && name === 'undone') {
      for (const row of service.replies.values()) {
        if (row.type === show + '.ok' && row.thread_id === B) row.waiting_for_operator = ['q-colour'];
        if (row.type === 'prompt.status.ok') row.question.current_thread_id = B;
      }
    }
    if (source === 'late') {
      addLateAnswer(service.replies.get(first).entries, name === 'replaced');
      service.replies.get(question({ type: 'prompt.list' })).questions = [];
    } else if (source && ['merged', 'replaced'].includes(name)) {
      // Keep only one clue that this is a combined page. The assistant stream itself has no origin.
      const reply = service.replies.get(first);
      reply.entries = reply.entries.filter(row => {
        if (row.pointer.thread_id === A) return source === 'event' && row.detail === 'merged';
        if (row.subject_kind === 'question') return source === 'question';
        if (row.subject_stream !== 'thread:' + A) return true;
        if (source === 'question' || row.subject_id !== 'a-2') return false;
        row.subject_stream = 'assistant:assistant'; return true;
      });
      reply.next_key = key(reply.entries.at(-1));
      if (source !== 'question') service.replies.get(question({ type: 'prompt.list' })).questions = [];
      if (source === 'list') {
        const lists = [...service.replies.values()].filter(r => r.type === 'thread_ledger.thread.list.ok');
        lists.find(r => r.view === 'open_attention').threads = lists.find(r => !r.view).threads;
      }
    }
    if (ordinary) {
      const reply = service.replies.get(first);
      addOrdinaryRows(reply.entries);
      if (gap) {
        // Keep this control independent of the assistant stream check.
        for (const row of reply.entries) if (row.subject_stream === 'assistant:assistant') row.subject_stream = 'chat:printer';
        if (name === 'lost-retry') reply.entries = reply.entries.filter(row => row.subject_id !== '6');
      }
    }
    let cursor = null;
    if (split) for (const at of [split].flat()) cursor = splitHistory(service.replies, at, cursor);
  }
  change(state, staleHistory);
  async function ask(frame, requestId = frame.request_id) {
    frames.push(frame);
    if (frame.type === show && denied && frame.thread_id === denied) throw new Error('Thread unavailable');
    const reply = service.replies.get(question(frame));
    if (!reply) { unknown.push(frame); throw new Error('Not recorded'); }
    if (reply.type.endsWith('.error')) {
      refusals.push([frame.type, frame.thread, reply.error_code]);
      throw { ...reply, request_id: requestId };
    }
    if (frame.type === show && frame.thread_id === privateOverview) {
      // thread_registry.shared_view keeps the merge pointer but omits protected detail.
      const { type, thread_id, state, canonical_thread_id, merged_into } = reply;
      return { type, thread_id, state, canonical_thread_id, merged_into, title: 'Private thread',
        text: thread_id + ' ' + state + ' Private thread', request_id: requestId };
    }
    if (held?.type === frame.type && (!held.id || held.id === frame.thread_id)) {
      const { wait } = held; held = null; await wait;
    }
    if (frame.type === show && frame.thread_id === B) { revisions.push(reply.revision); leads.push(reply.lead?.stream_id); }
    if (frame.type === timeline && frame.after_key && holdOlder) await holdOlder;
    return { ...structuredClone(reply), request_id: requestId };
  }
  const rpc = createThreadRpc({ authority: { isCurrent: (who, scope) => who === sender && scope === namespace && connectionState.open },
    client: { _ws: {}, _socketGeneration: 1, async sendCommand(frame, _prefix, options) {
      options.beforeSend();
      // The recording has no promises, so nothing is due here.
      if (frame.type === 'assistant.owed.checkins') {
        frames.push(frame);
        return { type: 'assistant.owed.checkins.ok', as_of: '2030-01-01T10:00:00Z', checkins: [] };
      }
      return ask(frame, options.requestId);
    } } });
  const cc = buildCc({ connectionState, on() {}, fire() {}, async call(channel, ...args) {
    if (channel === 'thread-scope:get') return { namespace: account };
    if (channel === 'chat-stream:prompt-list') return ask({ type: 'prompt.list' });
    if (channel === 'thread-ledger:timeline' && failNext && (failNext !== 'older' || args[2])) {
      failNext = false; timeouts++;
      throw Object.assign(new Error('Read timed out'), { code: 'thread_read_timeout' });
    }
    // The Web host passes no reason on.
    try { return await rpc[channel.split(':')[1]]({ sender }, ...args); }
    catch { throw Object.assign(new Error('Thread unavailable'), { code: 'thread_unavailable' }); }
  } }, {});
  const host = doc.querySelector('#host');
  const panel = await mountThreadPanel(host, { cc, env, openStore: async () => store, initialThreadId: link,
    cacheFor: () => shared?.cache, filingsFor: () => shared?.filings,
    boundary: createThreadShellBoundary({ readScope: cc.threadScopeGet }),
    onSummary: (id, model) => { questions = (model.questions || []).map(item => item.title); } });
  let closed = false;
  async function close() { if (!closed) { closed = true; await panel.destroy(); env.close(); } }
  t.after(close);
  await settle();
  const page = { host, frames, close, store, revisions, leads, refusals,
    state: change,
    async focus() { env.dispatchEvent(new env.Event('focus')); await settle(); },
    timeout(which = true) { failNext = which; }, get timeouts() { return timeouts; },
    watchPaints() {
      const paints = [], view = env.PentacleChatView;
      env.PentacleChatView = { ...view, replaceTranscriptHtml(element, html) {
        view.replaceTranscriptHtml(element, html);
        if (element.matches('.threads-detail .thread-inner')) paints.push({ text: element.textContent, words: page.words() });
      } };
      return paints;
    },
    holdOlder() { let release; holdOlder = new Promise(resolve => { release = resolve; }); return release; },
    deny(id) { denied = id; },
    switchAccount() { account = 'b'.repeat(64); },
    mergeInto(id, target) {
      const row = [...service.replies.values()].find(row => row.type === show + '.ok' && row.thread_id === id);
      Object.assign(row, { merged_into: target, canonical_thread_id: target, state: 'finished' });
    },
    holdNext(type, id) {
      let release;
      held = { type, id, wait: new Promise(resolve => { release = resolve; }) };
      return release;
    },
    async older() {
      const button = doc.querySelector('.threads-older');
      assert.ok(button && !button.disabled && !button.hidden);
      const count = frames.length;
      button.click(); await settle();
      assert.ok(frames.slice(count).some(f => f.type === timeline && f.after_key));
    },
    async wait(ms = 5000) {
      const end = now + ms;
      for (;;) {
        const next = [...timers].sort((a, b) => a[1] - b[1])[0];
        if (!next || next[1] > end) break;
        const [work, due] = next;
        // Browser timers keep advancing even while a refresh awaits its next page.
        timers.delete(work); now = due; work(); await settle();
      }
      now = end; await settle();
    },
    list: () => [...doc.querySelectorAll('.threads-row')].map(row => row.dataset.threadId).sort(),
    title: () => doc.querySelector('.threads-back')?.textContent ?? null,
    async open(id) { doc.querySelector(`.threads-row[data-thread-id="${id}"]`).click(); await settle(); },
    async back() { doc.querySelector('.threads-back').click(); await page.wait(); },
    async cut() { connectionState.open = false; await page.wait(); },
    box: () => doc.querySelector('.threads-compose:not([hidden]) [data-next-message]'),
    async type(text) { page.box().value = text; page.box().dispatchEvent(new env.Event('input', { bubbles: true })); await settle(); },
    async send() { doc.querySelector('[data-next-send]').click(); await settle(); },
    // The recorded messages on the page, from top to bottom.
    words() {
      const text = doc.querySelector('.threads-detail .thread-inner')?.textContent ?? '', found = [];
      for (const word of messages) for (let at = text.indexOf(word); at >= 0; at = text.indexOf(word, at + 1)) found.push([at, word]);
      return found.sort((a, b) => a[0] - b[0]).map(([, word]) => word);
    },
    questions: () => questions,
    about: id => frames.filter(frame => id === frame.thread_id || id === frame.thread),
    // Nothing was sent, and the page asked for nothing that the recording does not have.
    quiet() {
      assert.deepEqual(frames.filter(frame => /append\.v[12]$|start\.v2$/.test(frame.type)), []);
      assert.deepEqual(unknown, []);
    } };
  return page;
}

test('after combining, the list has only the remaining thread and its page has the messages of both', async t => {
  const page = await openPage(t, { state: 'before' });
  assert.deepEqual(page.list(), [A, B]);
  await page.open(A);
  assert.deepEqual(page.words(), pages('before')[A]);
  assert.deepEqual(page.questions(), ['Back of the cards']);
  await page.back(); await page.open(B);
  assert.deepEqual(page.words(), pages('before')[B]);
  assert.deepEqual(page.questions(), []);
  await page.back();
  page.state('merged'); await page.wait();
  assert.deepEqual(page.list(), [B]);
  await page.open(B);
  assert.equal(page.title(), titles[B]);
  assert.deepEqual(page.words(), pages('merged')[B]);
  assert.deepEqual(page.questions(), ['Back of the cards']);
  page.state('replaced'); await page.wait();
  assert.deepEqual(page.words(), pages('replaced')[B]);
  page.quiet();
});

for (const way of ['its next refresh', 'a press on Send', 'an old link']) {
  test(`a page of the combined thread stays there after ${way}, sends nothing and keeps the unsent words`, async t => {
    const store = storeFixture();
    await outbox(store).saveDraft(A, DRAFT);
    const page = await openPage(t, { state: way === 'an old link' ? 'merged' : 'before', store, link: A });
    if (way !== 'an old link') {
      assert.deepEqual(page.words(), pages('before')[A]);
      assert.equal(page.box().value, DRAFT);
      page.state('merged');
      await (way === 'a press on Send' ? page.send() : page.wait());
    }
    assert.deepEqual(page.words(), []);
    offered(page);
    assert.equal(await outbox(store).readDraft(A), DRAFT);
    assert.equal(await outbox(store).readDraft(B), null);
    page.quiet();
  });
}

function targetButton(page) {
  return [...page.host.querySelectorAll('button')].find(button => button.textContent === 'Open ' + titles[B]);
}
function offered(page) {
  const button = targetButton(page);
  assert.ok(button, 'missing authorized Open B action');
  assert.ok(!button.disabled && !button.closest('[hidden]'));
  assert.ok(page.host.textContent.includes('Combined into ' + titles[B]));
  assert.equal(page.box(), null);
  assert.deepEqual(page.words(), []);
  assert.deepEqual(page.about(B).map(f => f.type), [show], 'only the permission check, no B history');
  return button;
}
function unavailable(page) {
  assert.equal(targetButton(page), undefined);
  assert.ok(!page.host.textContent.includes(titles[B]));
  assert.deepEqual(page.words(), []);
  assert.equal(page.box(), null);
  assert.ok(!page.about(B).some(f => f.type !== show));
  page.quiet();
}

test('old link checks both threads again and opens B once, leaving the draft with A', async t => {
  const store = storeFixture();
  await outbox(store).saveDraft(A, DRAFT);
  const page = await openPage(t, { state: 'merged', store, link: A });
  const open = offered(page), count = page.frames.length;
  open.click(); open.click(); await settle();
  const later = page.frames.slice(count);
  const reads = later.filter(f => f.type === show).map(f => f.thread_id);
  assert.deepEqual(reads.slice(0, 2), [A, B]);
  assert.equal(later.filter(f => f.thread === B && f.type === timeline && !f.after_key).length, 1);
  assert.deepEqual(page.words(), pages('merged')[B]);
  assert.equal(page.box().value, '');
  assert.equal(await outbox(store).readDraft(B), null);
  await page.back(); page.state('undone'); await page.wait(); await page.open(A);
  assert.equal(page.box().value, DRAFT);
  assert.deepEqual(page.words(), pages('undone')[A]);
  page.quiet();
});

test('old link never reveals B from the list when the fresh target read fails', async t => {
  const page = await openPage(t, { state: 'merged', link: A, denied: B });
  assert.equal(page.about(B).length, 1, 'missing fresh target read');
  unavailable(page);
});

for (const change of ['deny A', 'deny B', 'other target', 'second merge', 'undo']) {
  test('old link refuses a stale click after ' + change, async t => {
    const page = await openPage(t, { state: 'merged', link: A });
    const open = offered(page);
    if (change === 'undo') page.state('undone');
    else if (change.startsWith('deny')) page.deny(change === 'deny A' ? A : B);
    else page.mergeInto(change === 'other target' ? A : B, 'thr-' + 'c'.repeat(32));
    open.click(); await settle();
    if (change === 'undo') {
      assert.equal(targetButton(page), undefined);
      assert.deepEqual(page.words(), pages('undone')[A]);
    } else unavailable(page);
    assert.ok(!page.about(B).some(f => f.type === timeline));
    page.quiet();
  });
}

for (const change of ['account', 'socket', 'selection']) {
  test('old link discards a late target read across a change of ' + change, async t => {
    const page = await openPage(t, { state: 'merged', link: A });
    const open = offered(page), release = page.holdNext(show, B);
    open.click(); await settle();
    assert.equal(page.about(B).length, 2);
    assert.equal(targetButton(page), undefined);
    if (change === 'account') page.switchAccount();
    if (change === 'socket') await page.cut();
    if (change === 'selection') await page.back();
    release(); await settle();
    if (change === 'selection') assert.deepEqual(page.list(), [B]);
    else unavailable(page);
    assert.ok(!page.about(B).some(f => f.type === timeline));
    page.quiet();
  });
}

test('old link drops the name and action on revoked access without a click', async t => {
  const page = await openPage(t, { state: 'merged', link: A });
  const stale = offered(page);
  page.deny(B); await page.wait();
  unavailable(page);
  stale.click(); await settle();
  unavailable(page);
});

test('an open combined source resumes A with its draft when undo is observed', async t => {
  const page = await openPage(t, { state: 'before', link: A });
  await page.type(DRAFT);
  page.state('merged'); await page.wait();
  const stale = offered(page);
  page.state('undone'); await page.wait();
  stale.click(); await settle();
  assert.equal(targetButton(page), undefined);
  assert.deepEqual(page.words(), pages('undone')[A]);
  assert.equal(page.box().value, DRAFT);
  assert.ok(!page.about(B).some(f => f.type === timeline));
  page.quiet();
});

for (const [which, id] of [['source', A], ['destination', B]]) {
  test('old link guard refuses a private overview for the ' + which, async t => {
    const page = await openPage(t, { state: 'merged', link: A, privateOverview: id });
    assert.equal(page.host.querySelector('.threads-links button'), null, 'private overview offered a link');
    unavailable(page);
    if (id === A) assert.deepEqual(page.about(B), []);
  });
  test('old link guard clears displayed permission on sibling denial of the ' + which, async t => {
    const shared = sharedReads(), page = await openPage(t, { state: 'merged', link: A, shared });
    const old = offered(page);
    shared.cache.deny(id, shared.filings.begin());
    assert.equal(targetButton(page), undefined, 'sibling denial left the action visible');
    unavailable(page);
    old.click(); await settle();
    unavailable(page);
  });
}

for (const tap of [false, true]) {
  test('old link guard fences a delayed confirmation after sibling denial during ' + (tap ? 'tap' : 'refresh'), async t => {
    const shared = sharedReads(), page = await openPage(t, { state: 'merged', link: A, shared });
    const old = offered(page), target = page.holdNext(show, B);
    if (tap) { old.click(); await settle(); } else await page.wait();
    const confirm = page.holdNext(show, A);
    target(); await settle();
    assert.equal(page.about(A).length, 4);
    shared.cache.deny(B, shared.filings.begin());
    confirm(); await settle();
    assert.ok(!targetButton(page) && !page.about(B).some(f => f.type === timeline), 'late answer outran denial');
    unavailable(page);
  });
}

test('after undo both threads are back with their own messages, later ones and the draft in their place', async t => {
  const store = storeFixture(), page = await openPage(t, { state: 'before', store });
  await page.open(A); await page.type(DRAFT); await page.back();
  page.state('replaced'); await page.wait();
  assert.deepEqual(page.list(), [B]);
  await page.open(B);
  assert.equal(page.box().value, '');
  await page.back();
  page.state('undone'); await page.wait();
  assert.deepEqual(page.list(), [A, B]);
  await page.open(A);
  assert.equal(page.title(), titles[A]);
  assert.deepEqual(page.words(), pages('undone')[A]);
  assert.deepEqual(page.questions(), ['Back of the cards']);
  assert.equal(page.box().value, DRAFT);
  await page.back(); await page.open(B);
  assert.deepEqual(page.words(), pages('undone')[B]);
  assert.deepEqual(page.questions(), []);
  assert.equal(page.box().value, '');
  page.state('lost-retry'); await page.wait();
  assert.deepEqual(page.words(), pages('lost-retry')[B], 'a message whose reply was lost is there once');
  page.quiet();
});

// The messages of the separated thread that an open page of the remaining one still shows.
const left = page => page.words().filter(word => pages('undone')[A].includes(word));
const nothingLeft = page => assert.equal(left(page).length, 0, `still on the page: ${left(page).join(' | ')}`);
const copies = page => [...page.host.querySelectorAll('[data-copy-text]')]
  .filter(button => pages('undone')[A].includes(button.dataset.copyText));
const sharedReads = () => ({ cache: createThreadReadCache(), filings: createFilingFreshness() });
async function onlyB(page, state) {
  page.quiet();
  nothingLeft(page);
  assert.equal(copies(page).length, 0);
  assert.deepEqual(page.questions(), []);
  assert.deepEqual(page.words(), pages(state)[B]);
  assert.equal(page.box().value, DRAFT);
  assert.equal(await outbox(page.store).readDraft(B), DRAFT);
}

test('a page of the remaining thread that stays open during undo gives the other messages back', async t => {
  const page = await openPage(t, { state: 'replaced', link: B });
  assert.deepEqual(page.words(), pages('replaced')[B]);
  page.state('undone'); await page.wait();
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['290b88be7142', 'e369f5c432ab']);
  assert.deepEqual(page.questions(), []);
  page.quiet();
  nothingLeft(page);
  assert.deepEqual(page.words(), pages('undone')[B]);
});

test('a page of the remaining thread that stays open loses the other messages when access to them ends', async t => {
  const page = await openPage(t, { state: 'replaced', link: B });
  assert.deepEqual(page.words(), pages('replaced')[B]);
  await page.type(DRAFT);
  page.state('undone'); await page.wait();
  await onlyB(page, 'undone');
  page.state('lost-retry'); await page.wait();
  await onlyB(page, 'lost-retry');
  page.state('revoked'); await page.wait();
  assert.equal(page.revisions.at(-1), page.revisions.at(-2));
  await onlyB(page, 'revoked');
});

test('undo clears the earlier page on the first refresh and at 15 and 60 seconds', async t => {
  const page = await openPage(t, { state: 'replaced', link: B, split: 'b-2' });
  assert.equal(page.host.ownerDocument.hidden, false);
  assert.deepEqual(left(page), []);
  await page.older();
  assert.deepEqual(page.words(), pages('replaced')[B]);
  assert.ok(copies(page).length);
  await page.type(DRAFT);
  page.state('undone'); await page.wait();
  assert.equal(page.revisions.at(-1).slice(0, 12), 'e369f5c432ab');
  await onlyB(page, 'undone');
  for (const seconds of [15, 45]) {
    const before = page.revisions.length;
    await page.wait(seconds * 1000);
    assert.equal(page.revisions.length - before, seconds / 5);
    await onlyB(page, 'undone');
  }
});

test('a timeout after the changed show cannot leave or restore the earlier messages', async t => {
  const page = await openPage(t, { state: 'replaced', link: B, split: 'b-2' });
  await page.older(); await page.type(DRAFT);
  assert.deepEqual(page.words(), pages('replaced')[B]);
  page.state('undone'); page.timeout(); await page.wait();
  assert.equal(page.timeouts, 1);
  assert.equal(page.revisions.at(-1).slice(0, 12), 'e369f5c432ab');
  await onlyB(page, 'undone');
  page.state('lost-retry'); await page.wait();
  await onlyB(page, 'lost-retry');
  page.timeout(); await page.wait();
  assert.equal(page.timeouts, 2);
  await onlyB(page, 'lost-retry');
});

test('a new revision while still combined keeps authorized older messages and adds no idle reads', async t => {
  const page = await openPage(t, { state: 'merged', link: B, split: 'b-2' });
  await page.older(); await page.type(DRAFT);
  assert.deepEqual(page.words(), pages('merged')[B]);
  page.state('replaced'); await page.wait();
  assert.notEqual(page.revisions[0], page.revisions.at(-1));
  assert.deepEqual(page.words(), pages('replaced')[B]);
  const start = page.frames.length;
  await page.wait(15000);
  assert.deepEqual(page.frames.slice(start).map(f => f.type),
    Array(3).fill([show, timeline, 'thread_ledger.thread.pending.v2']).flat());
  assert.deepEqual(page.words(), pages('replaced')[B]);
  assert.equal(page.box().value, DRAFT);
  page.quiet();
});

for (const opening of [true, false]) {
  test(opening ? 'an opening read overtaken by an ordinary revision retries once'
    : 'an older read overtaken by an ordinary revision retries once at the same cursor', async t => {
    const page = await openPage(t, { state: 'undone', split: opening ? null : 'b-2' });
    if (!opening) await page.open(B);
    const start = page.frames.length, release = page.holdNext(timeline);
    await (opening ? page.open(B) : page.older());
    const reads = () => page.frames.slice(start).filter(f => f.type === timeline);
    assert.equal(reads().length, 1);
    assert.equal(!!reads()[0].after_key, !opening);
    page.state('lost-retry'); await page.focus();
    assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['e369f5c432ab', 'e91e3bde32ca']);
    assert.equal(reads().length, 1);
    release(); await settle();
    assert.ok(reads().length === 2, 'the overtaken page was not requested exactly once more');
    assert.deepEqual(reads()[1].after_key, reads()[0].after_key);
    assert.deepEqual(page.words(), pages(opening ? 'lost-retry' : 'undone')[B]);
    await page.wait();
    assert.deepEqual(page.words(), pages('lost-retry')[B]);
    page.quiet();
  });
}

test('a second revision during the repeated opening read cannot start a retry loop', async t => {
  const page = await openPage(t, { state: 'undone' });
  const first = page.holdNext(timeline);
  await page.open(B);
  page.state('lost-retry'); await page.focus();
  const second = page.holdNext(timeline);
  first(); await settle();
  const count = () => page.frames.filter(f => f.type === timeline).length;
  assert.ok(count() === 2, 'no repeat to interrupt');
  page.state('undone'); await page.focus();
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['e369f5c432ab', 'e91e3bde32ca', 'e369f5c432ab']);
  second(); await settle();
  assert.equal(count(), 2);
  assert.deepEqual(page.words(), []);
  await page.wait();
  assert.deepEqual(page.words(), pages('undone')[B]);
  page.quiet();
});

test('a refusal for B cannot lose a pending question in A', async t => {
  const shared = sharedReads(), page = await openPage(t, { state: 'undone', shared });
  const release = page.holdNext('prompt.status');
  await page.open(A);
  assert.ok(page.frames.some(f => f.type === 'prompt.status' && f.question_id === 'q-colour'));
  assert.deepEqual(page.questions(), []);
  shared.cache.deny(B, shared.filings.begin());
  release(); await settle();
  assert.ok(page.questions().length === 1, 'the unrelated refusal swallowed the pending question');
  assert.deepEqual(page.questions(), ['Back of the cards']);
  assert.deepEqual(page.words(), pages('undone')[A]);
  page.quiet();
});

test('a question assigned to B after separation survives later lists showing A separately', async t => {
  const shared = sharedReads(), list = await openPage(t, { state: 'replaced', shared });
  const page = await openPage(t, { state: 'replaced', link: B, shared, source: 'question', assigned: true });
  assert.deepEqual(page.questions(), ['Back of the cards']);
  page.state('undone'); list.state('undone'); await list.wait();
  assert.deepEqual(list.list(), [A, B]);
  await page.wait();
  assert.ok(page.questions().length === 1, 'the assigned question was never read again');
  const count = page.frames.length;
  await list.wait();
  assert.deepEqual(page.questions(), ['Back of the cards']);
  assert.equal(page.frames.length, count);
  assert.deepEqual(page.words(), pages('undone')[B]);
  page.quiet(); list.quiet();
});

for (const mode of ['newest', 'older', 'gap']) {
  test(mode === 'gap' ? 'a failed gap check in an ordinary thread keeps every loaded row'
    : mode === 'older' ? 'an ordinary append checks the older assistant exchange and stops there'
    : 'an ordinary append keeps questions and assistant messages at every paint without extra reads', async t => {
    const gap = mode === 'gap', split = gap ? 'b-2' : mode === 'older' ? ['b-2', 'colour'] : 'colour';
    const page = await openPage(t, { state: 'undone', link: B, split, ordinary: true, gap });
    if (mode === 'older') await page.older();
    await page.older(); await page.type(DRAFT);
    const present = text => ordinaryWords.every(word => text.includes(word));
    assert.ok(present(page.host.querySelector('.thread-inner').textContent));
    assert.deepEqual(page.words(), pages('undone')[B]);
    const paints = page.watchPaints(), start = page.frames.length;
    page.state('lost-retry');
    if (gap) page.timeout('older');
    await page.wait();
    assert.notEqual(page.revisions[0], page.revisions.at(-1));
    assert.ok(paints.length > 0);
    assert.ok(paints.every(paint => present(paint.text)), 'an ordinary question or assistant message disappeared');
    if (gap) {
      assert.ok(page.timeouts === 1, 'the gap did not trigger an older read');
      assert.deepEqual(page.words(), pages('undone')[B]);
      await page.wait();
    } else if (mode === 'older') {
      const calls = page.frames.slice(start);
      assert.ok(calls.filter(f => f.type === timeline).length === 2, 'the read did not stop at the older assistant exchange');
      assert.deepEqual(calls.map(f => f.type), [show, timeline, timeline, 'thread_ledger.thread.pending.v2']);
      assert.equal(calls[2].after_key[1], 'b-2');
    } else {
      assert.deepEqual(page.frames.slice(start).map(f => f.type), [show, timeline, 'thread_ledger.thread.pending.v2']);
    }
    assert.ok(paints.every(paint => present(paint.text) && pages('undone')[B].every(word => paint.words.includes(word))));
    await onlyB(page, 'lost-retry');
  });
}

for (const mode of ['quick', 'hung', 'failed']) {
  test('undo removes a late assistant answer above the unloaded merge event on a ' + mode + ' read', async t => {
    const page = await openPage(t, { state: 'replaced', link: B, source: 'late', split: ['b-2', 'ink'] });
    const text = () => page.host.querySelector('.thread-inner').textContent;
    const answer = () => text().includes(lateAnswer);
    const taps = () => [...page.host.querySelectorAll('[data-copy-text]')].filter(el => el.dataset.copyText === lateAnswer);
    assert.equal(answer(), false);
    await page.older(); await page.type(DRAFT);
    assert.equal(answer(), true);
    assert.ok(taps().length);
    assert.deepEqual(page.questions(), []);
    const original = pages('undone')[B].slice(-2);
    assert.deepEqual(page.words(), original);
    const start = page.frames.length, paints = page.watchPaints();
    const release = mode === 'hung' && page.holdOlder();
    if (mode === 'failed') page.timeout('older');
    page.state('undone'); await page.wait();
    assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['290b88be7142', 'e369f5c432ab']);
    if (release) {
      await page.wait(4999);
      assert.ok(answer(), 'the late answer disappeared before the deadline');
      await page.wait(1);
    }
    assert.ok(!answer(), 'the late assistant answer stayed on the page');
    assert.equal(taps().length, 0);
    assert.ok(paints.length && paints.every(paint => ordinaryWords.slice(0, 2).every(word => paint.text.includes(word))),
      'a confirmed chat row or an ordinary question disappeared');
    assert.ok(paints.every(paint => JSON.stringify(paint.words) === JSON.stringify(original)));
    if (mode === 'failed') {
      assert.equal(page.timeouts, 1);
      await page.wait();
    } else {
      assert.equal(page.frames.slice(start).filter(f => f.type === timeline).length, 2);
      if (release) { release(); await settle(); }
    }
    assert.equal(answer(), false);
    assert.deepEqual(page.words(), original);
    assert.equal(page.box().value, DRAFT);
    assert.equal(await outbox(page.store).readDraft(B), DRAFT);
    page.quiet();
  });
}

test('a new reply in a combined thread keeps the other messages at every paint', async t => {
  const page = await openPage(t, { state: 'merged', link: B, split: 'b-2' });
  await page.older(); await page.type(DRAFT);
  assert.deepEqual(page.words(), pages('merged')[B]);
  const paints = page.watchPaints(), start = page.frames.length;
  page.state('replaced'); await page.wait();
  assert.deepEqual(page.words(), pages('replaced')[B]);
  const older = page.frames.slice(start).filter(f => f.type === timeline && f.after_key);
  assert.ok(older.length === 1 && older[0].after_key[1] === 'b-2', 'the changed show skipped the loaded continuation');
  assert.ok(paints.length > 0);
  assert.ok(paints.every(paint => pages('merged')[B].every(word => paint.words.includes(word))),
    'authorized combined messages blinked during refresh');
  assert.equal(page.box().value, DRAFT);
  page.quiet();
});

for (const hung of [false, true]) {
  test(hung ? 'a stalled undo hides the other messages at five seconds and stays safe at 15 and 60'
    : 'a quick undo replaces all pages together without losing an own message', async t => {
    const page = await openPage(t, { state: 'replaced', link: B, split: 'b-2' });
    await page.older(); await page.type(DRAFT);
    const combined = pages('replaced')[B], own = pages('undone')[B];
    assert.deepEqual(page.words(), combined);
    const paints = page.watchPaints(), release = page.holdOlder(), start = page.frames.length;
    page.state('undone'); await page.wait();
    assert.equal(page.revisions.at(-1).slice(0, 12), 'e369f5c432ab');
    if (hung) await page.wait(4999);
    assert.ok(left(page).length === 3, 'the earlier page disappeared before the swap or deadline');
    const held = page.frames.slice(start).filter(frame => frame.type === timeline && frame.after_key);
    if (hung) {
      const reads = () => page.frames.filter(f => f.type === show || f.type === timeline).length;
      const count = reads();
      for (const delay of [1, 10000, 45000]) {
        await page.wait(delay);
        await onlyB(page, 'undone');
        assert.equal(reads(), count, 'no polling while the read is stalled');
      }
    }
    release(); await settle();
    await onlyB(page, 'undone');
    assert.equal(held.length, 1);
    const states = paints.map(paint => JSON.stringify(paint.words));
    const swap = states.indexOf(JSON.stringify(own));
    assert.ok(swap >= 0);
    assert.ok(states.every((state, i) => state === JSON.stringify(i < swap ? combined : own)));
  });
}

test('undo cannot admit a stale earlier page when the newest rows name only B', async t => {
  const page = await openPage(t, { state: 'replaced', link: B, split: 'b-2' });
  assert.deepEqual(page.words(), pages('replaced')[B].slice(-2));
  await page.type(DRAFT);
  const release = page.holdOlder();
  await page.older();
  const start = page.frames.length;
  page.state('undone'); await page.wait();
  assert.equal(page.revisions.at(-1).slice(0, 12), 'e369f5c432ab');
  assert.equal(page.frames.slice(start).filter(f => f.type === timeline).length, 1);
  release(); await settle();
  nothingLeft(page);
  await page.older();
  await onlyB(page, 'undone');
});

test('a second change cannot postpone the first deadline or revive a late combined reply', async t => {
  const page = await openPage(t, { state: 'merged', link: B, split: 'b-2' });
  await page.older(); await page.type(DRAFT);
  const first = page.holdOlder();
  page.state('replaced'); await page.wait();
  await page.wait(3000);
  const second = page.holdOlder();
  page.state('undone'); await page.focus();
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['d4a6a37b2388', '290b88be7142', 'e369f5c432ab']);
  await page.wait(1999);
  assert.ok(left(page).length === 3, 'the earlier page disappeared before the swap or deadline');
  await page.wait(1);
  nothingLeft(page);
  assert.deepEqual(page.words(), pages('merged')[B].filter(word => pages('undone')[B].includes(word)));
  assert.equal(page.frames.filter(f => f.after_key && f.type === timeline).length, 3);
  second(); await settle(); await onlyB(page, 'undone');
  first(); await settle(); await onlyB(page, 'undone');
});

test('a confirmed gap withdraws the other messages before the next page returns at unchanged revision', async t => {
  const page = await openPage(t, { state: 'lost-retry', link: B, staleHistory: 'replaced', split: 'b-1' });
  await page.older(); await page.type(DRAFT);
  assert.deepEqual(page.words(), pages('replaced')[B]);
  const release = page.holdOlder(), start = page.frames.length;
  page.state('revoked'); await page.wait();
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['e91e3bde32ca', 'e91e3bde32ca']);
  nothingLeft(page);
  assert.equal(copies(page).length, 0);
  assert.ok(page.frames.slice(start).some(f => f.type === timeline && f.after_key));
  release(); await settle();
  await onlyB(page, 'revoked');
});

test('a shared list showing A separately withdraws its messages and question immediately', async t => {
  const shared = sharedReads(), list = await openPage(t, { state: 'replaced', shared });
  const page = await openPage(t, { state: 'replaced', link: B, shared });
  await page.type(DRAFT);
  assert.deepEqual(list.list(), [B]);
  assert.deepEqual(page.words(), pages('replaced')[B]);
  assert.deepEqual(page.questions(), ['Back of the cards']);
  const release = page.holdNext(show);
  page.state('undone'); list.state('undone'); await list.wait();
  assert.deepEqual(list.list(), [A, B]);
  assert.equal(page.revisions.length, 1);
  list.quiet(); await onlyB(page, 'undone');
  assert.equal(shared.cache.pages.has(B), false);
  release(); await settle();
  await onlyB(page, 'undone');
});

test('a verified question origin alone protects its unmarked row and action through timeout and recovery', async t => {
  const page = await openPage(t, { state: 'merged', link: B, split: 'b-2', source: 'question' });
  await page.older(); await page.type(DRAFT);
  const questionVisible = () => page.host.querySelector('.thread-inner').textContent.includes('Back of the cards');
  assert.ok(questionVisible());
  assert.deepEqual(left(page), []);
  assert.deepEqual(page.questions(), ['Back of the cards']);
  const release = page.holdOlder();
  page.state('replaced'); await page.wait();
  assert.ok(questionVisible(), 'the unmarked question disappeared before the deadline');
  await page.wait(5000);
  assert.ok(!questionVisible(), 'the unmarked question stayed visible');
  assert.deepEqual(page.questions(), []);
  release(); await settle();
  assert.ok(questionVisible());
  assert.deepEqual(page.questions(), ['Back of the cards']);
  assert.equal(page.box().value, DRAFT);
  page.quiet();
});

for (const source of ['event', 'list']) {
  test(`a merge ${source} protects an assistant message without a marked message`, async t => {
    const page = await openPage(t, { state: 'replaced', link: B, split: 'b-2', source });
    await page.older(); await page.type(DRAFT);
    assert.deepEqual(left(page), ['Please order a sample sheet.']);
    assert.deepEqual(page.questions(), []);
    page.state('undone'); page.timeout(); await page.wait();
    assert.equal(page.timeouts, 1);
    await onlyB(page, 'undone');
    await page.wait();
    await onlyB(page, 'undone');
  });
}

test('a current timeline removes stale combined rows even at the same B revision', async t => {
  // Model stale history explicitly. Both shows are unmodified and the second timeline is authoritative.
  const page = await openPage(t, { state: 'lost-retry', link: B, staleHistory: 'replaced' });
  assert.deepEqual(page.words(), pages('replaced')[B]);
  await page.type(DRAFT);
  page.state('revoked'); await page.wait();
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['e91e3bde32ca', 'e91e3bde32ca']);
  assert.ok(page.words().includes(pages('revoked')[B].at(-1)));
  await onlyB(page, 'revoked');
  for (const seconds of [15, 45]) {
    const before = page.revisions.length;
    await page.wait(seconds * 1000);
    assert.equal(page.revisions.length - before, seconds / 5);
    await onlyB(page, 'revoked');
  }
});

test('a shared list redacting A withdraws stale rows before another read of B', async t => {
  const shared = sharedReads();
  const list = await openPage(t, { state: 'lost-retry', shared });
  const page = await openPage(t, { state: 'lost-retry', link: B, shared, staleHistory: 'replaced' });
  assert.deepEqual(list.list(), [A, B]);
  assert.ok(list.host.textContent.includes(titles[A]));
  await page.type(DRAFT);
  assert.deepEqual(page.words(), pages('replaced')[B]);
  list.state('revoked'); await list.wait();
  assert.ok(list.host.textContent.includes('Private thread'));
  list.quiet();
  assert.equal(page.revisions.length, 1);
  await onlyB(page, 'undone');
  page.state('revoked'); await page.wait();
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['e91e3bde32ca', 'e91e3bde32ca']);
  await onlyB(page, 'revoked');
});

test('denial in another reader immediately removes selected text, copy actions and questions', async t => {
  const shared = sharedReads();
  const other = await openPage(t, { state: 'lost-retry', link: A, shared });
  const page = await openPage(t, { state: 'replaced', link: B, shared });
  assert.deepEqual(other.words(), pages('lost-retry')[A]);
  assert.deepEqual(page.words(), pages('replaced')[B]);
  assert.deepEqual(page.questions(), ['Back of the cards']);
  await page.type(DRAFT);
  const button = copies(page)[0];
  const doc = page.host.ownerDocument;
  doc.getSelection().selectAllChildren(button.closest('article'));
  assert.equal(doc.getSelection().isCollapsed, false);
  const before = page.frames.length;
  other.state('revoked'); await other.wait();
  assert.deepEqual(other.words(), []);
  assert.ok(other.refusals.some(([type, id, code]) => type === timeline && id === A && code === 'thread_public_append_unauthorized'));
  other.quiet();
  assert.equal(page.frames.slice(before).some(f => f.type === show), false);
  await onlyB(page, 'undone');
  assert.equal(button.isConnected, false);
  assert.equal(shared.cache.pages.has(B), false);
  page.state('revoked'); page.timeout(); await page.wait();
  assert.equal(page.timeouts, 1);
  await onlyB(page, 'undone');
  await page.wait();
  await onlyB(page, 'revoked');
});

test('an earlier page in flight before denial cannot put the other messages back', async t => {
  const shared = sharedReads();
  const page = await openPage(t, { state: 'lost-retry', link: B, shared, staleHistory: 'replaced', split: 'b-2' });
  const other = await openPage(t, { state: 'lost-retry', link: A, shared });
  assert.deepEqual(other.words(), pages('lost-retry')[A]);
  const release = page.holdOlder();
  await page.older();
  assert.deepEqual(left(page), []);
  other.state('revoked'); await other.wait();
  assert.deepEqual(other.words(), []);
  assert.ok(other.refusals.some(([type, id]) => type === timeline && id === A));
  other.quiet();
  release(); await settle();
  page.quiet();
  nothingLeft(page);
  assert.equal(page.host.querySelector('.threads-older').disabled, false);
  page.state('revoked'); await page.type(DRAFT); await page.wait();
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['e91e3bde32ca', 'e91e3bde32ca']);
  await page.older();
  await onlyB(page, 'revoked');
});

test('offline from combined to revoked reopens B with its draft and only its own messages', async t => {
  const page = await openPage(t, { state: 'replaced', link: B });
  assert.deepEqual(page.words(), pages('replaced')[B]);
  await page.type(DRAFT); await page.cut();
  assert.deepEqual(page.words(), []);
  assert.equal(copies(page).length, 0);
  page.quiet(); await page.close();
  const back = await openPage(t, { state: 'revoked', link: B, store: page.store });
  await onlyB(back, 'revoked');
});

test('combining and undo behind a lost connection show the same after it is back', async t => {
  const store = storeFixture(), first = await openPage(t, { state: 'before', store, link: A });
  await first.type(DRAFT);
  await first.cut();
  assert.deepEqual(first.words(), []);
  await first.close();

  const second = await openPage(t, { state: 'merged', store, link: A });
  assert.deepEqual(second.words(), []);
  offered(second);
  await second.back(); await second.open(B);
  assert.deepEqual(second.words(), pages('merged')[B]);
  assert.equal(second.box().value, '');
  await second.cut(); await second.close();

  const third = await openPage(t, { state: 'undone', store, link: A });
  assert.deepEqual(third.words(), pages('undone')[A]);
  assert.equal(third.box().value, DRAFT);
  await third.back();
  assert.deepEqual(third.list(), [A, B]);
  await third.open(B);
  assert.deepEqual(third.words(), pages('undone')[B]);
  for (const page of [first, second, third]) page.quiet();
});

test('after access to a separated thread has ended, neither its open page nor a new one shows or does anything of it', async t => {
  const hidden = [titles[A], ...pages('lost-retry')[A], 'Back of the cards', 'Should the back be blue?', 'Paper compared'];
  const nothing = async page => {
    if (page.box()) { await page.type('Anything'); await page.send(); }
    assert.deepEqual(hidden.filter(word => page.host.innerHTML.includes(word)), []);
    assert.deepEqual(page.questions(), []);
  };
  const open = await openPage(t, { state: 'lost-retry', link: A });
  assert.deepEqual(open.words(), pages('lost-retry')[A]);
  open.state('revoked'); await open.wait();
  await nothing(open);

  // Today's rule for a thread of another person: the list may keep its row under the neutral name "Private thread".
  const loaded = await openPage(t, { state: 'revoked', link: A });
  await nothing(loaded);
  await loaded.back();
  assert.ok(loaded.list().includes(B));
  assert.deepEqual(hidden.filter(word => loaded.host.innerHTML.includes(word)), []);
  await loaded.open(B);
  assert.deepEqual(loaded.words(), pages('revoked')[B]);
  assert.deepEqual(hidden.filter(word => loaded.host.innerHTML.includes(word)), []);
  for (const page of [open, loaded]) page.quiet();
});

test('undo and a new agent in the same show remove the older combined messages on that refresh', async t => {
  const page = await openPage(t, { state: 'merged', link: B, split: 'b-2' });
  await page.older(); await page.type(DRAFT);
  assert.deepEqual(page.words(), pages('merged')[B]);
  assert.ok(copies(page).length);
  const start = page.frames.length;
  page.state('undone'); await page.wait();
  assert.deepEqual(page.leads, ['localhost:seat-b', 'localhost:seat-c']);
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['d4a6a37b2388', 'e369f5c432ab']);
  await onlyB(page, 'undone');
  // B's oldest event (3) is newer than A's (1). The second page now proves
  // the end itself, so no third request or retry control is needed.
  assert.deepEqual(page.frames.slice(start).filter(f => f.type === timeline).map(f => f.after_key?.[1]), [undefined, 'b-2']);
  assert.equal(page.host.querySelector('.threads-older').hidden, true);
});

test('a new agent in an ordinary thread preserves every paint and adds no history requests', async t => {
  const page = await openPage(t, { state: 'before', link: B, split: 'colour', ordinary: true });
  await page.older(); await page.type(DRAFT);
  const original = [...ordinaryWords, ...pages('before')[B]];
  const intact = text => original.every(word => text.includes(word));
  assert.ok(intact(page.host.querySelector('.thread-inner').textContent));
  const paints = page.watchPaints(), start = page.frames.length;
  page.state('undone'); await page.wait();
  assert.deepEqual(page.leads, ['localhost:seat-b', 'localhost:seat-c']);
  assert.deepEqual(page.revisions.map(r => r.slice(0, 12)), ['edde2188e2bd', 'e369f5c432ab']);
  const reads = () => page.frames.slice(start).filter(f => f.type === show || f.type === timeline).map(f => f.type);
  assert.deepEqual(reads(), [show, timeline]);
  await onlyB(page, 'undone');
  await page.wait();
  assert.ok(paints.length && paints.every(paint => intact(paint.text)), 'a change of agent interrupted the ordinary transcript');
  assert.deepEqual(reads(), [show, timeline, show, timeline]);
  await onlyB(page, 'undone');
});
