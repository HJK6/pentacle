'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const { buildCc } = require('../renderer/web_cc');
const { createThreadRpc } = require('../server/thread_rpc');
const { mountThreadPanel } = require('../renderer/next/thread_panel');
const { renderThreadStatusContent } = require('../renderer/next/thread_status_content');
const { readAssistantHistoryPage } = require('../renderer/next/threads_read_model');
const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

const tick = () => new Promise(resolve => setImmediate(resolve));
const key = row => [row.happened_at, row.subject_id, row.subject_kind, row.subject_stream];
const rows = count => Array.from({ length: count }, (_, index) => ({
  ...wire.timeline.entries[0], subject_id: 'post-' + (count - index),
  happened_at: new Date(Date.UTC(2026, 0, 1, 0, 0, count - index)).toISOString(),
  full_text: true, text: 'Message ' + (count - index),
}));
function page(entries, more) {
  return { ...wire.timeline, entries, next_key: entries.length ? key(entries.at(-1)) : null,
    ...(more !== undefined && { has_more: more }) };
}

// Mount the real Chat and Status views through the browser and scoped RPC.
// Only the daemon, in-memory store and browser connection are synthetic.
async function open(t, timeline, { show = () => wire.show, list = wire.list } = {}) {
  const { window: env } = new JSDOM('<main></main>');
  installSharedChatView(env);
  const scope = { namespace: 'a'.repeat(64) };
  const sender = {}, calls = [], data = new Map();
  const connectionState = { open: true, epoch: 1 };
  const rpc = createThreadRpc({
    authority: { isCurrent: (owner, ns) => owner === sender && ns === scope.namespace && connectionState.open },
    client: { _ws: {}, _socketGeneration: 1, async sendCommand(frame, prefix, options) {
      options.beforeSend();
      if (frame.type === 'thread_ledger.thread.list') return list;
      if (frame.type === 'thread_ledger.thread.show') return show();
      if (frame.type === 'thread_ledger.timeline') {
        calls.push(frame);
        return timeline(frame);
      }
      return { type: prefix + '.ok', thread_id: wire.show.thread_id, request_id: options.requestId };
    } },
  });
  const cc = buildCc({ connectionState, on() {}, fire() {}, call(channel, ...args) {
    if (channel === 'thread-scope:get') return Promise.resolve(scope);
    return rpc[channel.split(':')[1]]({ sender }, ...args);
  } }, {});
  const root = env.document.querySelector('main');
  let model;
  const panel = await mountThreadPanel(root, { cc, env, onSummary: (_, value) => { model = value; },
    boundary: createThreadShellBoundary({ readScope: cc.threadScopeGet }),
    openStore: async () => ({ close() {}, transact: async fn => fn({
      get: async k => data.get(k), put: async (k, value) => data.set(k, structuredClone(value)),
    }) }),
  });
  t.after(async () => { await panel.destroy(); env.close(); });
  root.querySelector('[aria-label="Open Existing"]').click();
  await tick();
  const control = label => [...root.querySelectorAll('button')].find(b => b.textContent === label && !b.hidden);
  async function check(expected) {
    const chip = root.querySelector('.thread-status-chip');
    assert.ok(chip && !chip.hidden, 'the current thread must have a status panel');
    const chat = !!control('Show earlier messages');
    chip.click();
    await tick();
    assert.equal(root.querySelector('.thread-status-panel').hidden, false);
    const status = !!control('More thread events');
    chip.click();
    await tick();
    assert.deepEqual({ chat, status }, { chat: expected, status: expected });
  }
  return { check, calls, root, earlier: () => control('Show earlier messages'),
    async refresh() { await panel.refreshReview(); await tick(); },
    emptyNotice() {
      assert.equal(model.timelineStarted, true);
      const status = env.document.createElement('div');
      renderThreadStatusContent(status, { ...model, summary: { events: [], decisions: [], eventsLoaded: true, decisionsLoaded: true } });
      return status.textContent.includes('No events yet');
    } };
}

for (const count of [0, 3, 50, 51]) {
  test('Chat and Status require service evidence with ' + count + ' ledger rows', async t => {
    const history = rows(count);
    const view = await open(t, frame => frame.after_key
      ? page(history.slice(50), false)
      : page(history.slice(0, 50), count > 50));
    await view.check(count > 50);
    assert.equal(view.calls.length, 1, 'explicit service answer needs no follow-up');
    if (count === 51) {
      view.earlier().click();
      await tick();
      assert.deepEqual(view.calls[1].after_key, key(history[49]));
      await view.check(false);
      assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 51);
    }
  });
}

test('a malformed older flag never becomes a button or a legacy read', async t => {
  const view = await open(t, () => page(rows(1), 'true'));
  await view.check(false);
  assert.equal(view.calls.length, 1);
});

test('legacy cursor alone is inconclusive until one strictly older row arrives', async t => {
  const history = rows(51);
  let finish;
  const pending = new Promise(resolve => { finish = resolve; });
  const view = await open(t, frame => frame.after_key ? pending : page(history.slice(0, 50)));
  try {
    await view.check(false);
  } finally {
    finish(page(history.slice(50)));
  }
  await tick();
  await view.check(true);
  assert.equal(view.calls.length, 2);
  assert.equal(view.calls[1].limit, 1);
  assert.deepEqual(view.calls[1].after_key, key(history[49]));
  assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 50);
});

for (const outcome of ['empty', 'repeated', 'newer', 'failed']) {
  test('legacy lookahead keeps both controls hidden when ' + outcome, async t => {
    const [newer, last] = rows(2);
    const view = await open(t, frame => {
      if (!frame.after_key) return page([last]);
      if (outcome === 'failed') throw new Error('Read failed');
      return page(outcome === 'empty' ? [] : [outcome === 'newer' ? newer : last]);
    });
    await view.check(false);
    assert.equal(view.calls.length, 2);
    assert.equal(view.calls[1].limit, 1);
    assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 1);
  });
}

test('a malformed refresh withdraws both controls until a fresh page', async t => {
  const history = rows(51), first = page(history.slice(0, 50), true);
  let latest = first;
  const view = await open(t, () => latest);
  await view.check(true);
  latest = { ...first, next_key: null };
  await view.refresh();
  await view.check(false);
  assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 50);
  latest = first;
  await view.refresh();
  await view.check(true);
});

test('withdrawal of the last two messages exhausts the changed boundary', async t => {
  const history = rows(51);
  let latest = page(history.slice(0, 50), true);
  const view = await open(t, () => latest);
  await view.check(true);
  latest = page(history.slice(0, 49), false);
  await view.refresh();
  await view.check(false);
  assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 49);
});

test('a newer refresh keeps the proven boundary of a loaded second page', async t => {
  const history = rows(102);
  let start = 1;
  const view = await open(t, frame => frame.after_key
    ? page(history.slice(51, 101), true) : page(history.slice(start, start + 50), true));
  view.earlier().click(); await tick();
  start = 0; await view.refresh();
  await view.check(true);
  assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 101);
});

for (const direction of ['same', 'newer']) {
  test('ledger continuation rejects a ' + direction + ' boundary', async t => {
    const [newer, first] = rows(2);
    const view = await open(t, frame => page([frame.after_key && direction === 'newer' ? newer : first], true));
    await view.check(true);
    view.earlier().click(); await tick();
    await view.check(false);
    assert.equal(view.calls.length, 2);
    assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 1);
  });

  test('earlier Home continuation rejects a ' + direction + ' boundary', () => {
    const [newer, first] = rows(2);
    const id = wire.show.thread_id, stream = 'fixture:home';
    const reply = { ...page([direction === 'newer' ? newer : first], true),
      type: 'thread_ledger.assistant.home.history.ok', stream_id: stream, source_thread_id: id };
    assert.throws(() => readAssistantHistoryPage(reply, id, stream, undefined, key(first)), /cursor/i);
  });
}

test('a matching but invalid timestamp cannot prove older history', async t => {
  const [last] = rows(1);
  const view = await open(t, frame => page([frame.after_key ? { ...last, happened_at: '!' } : last]));
  assert.equal(view.calls.length, 2);
  await view.check(false);
});

test('an inconclusive legacy lookup cannot declare an empty Status log', async t => {
  const view = await open(t, frame => {
    if (frame.after_key) throw new Error('Read failed');
    return page(rows(1));
  });
  await view.check(false);
  assert.equal(view.emptyNotice(), false);
});

test('a confirmed last page allows an empty Status log', async t => {
  const view = await open(t, () => page(rows(1), false));
  await view.check(false);
  assert.equal(view.emptyNotice(), true);
});

function retryHistory(root) {
  const button = [...root.querySelectorAll('button')].find(b =>
    !b.closest('[hidden]') && !b.disabled && /retry.*history/i.test(b.textContent));
  assert.ok(button, 'unknown history must offer a retry in the open view');
  return button;
}

test('a shifted overlap cannot revive invalidated proof at the retained cursor', async t => {
  const history = rows(52);
  const retained = key(history[50]); // Message 2
  let latest = page(history.slice(1, 51), true);
  const view = await open(t, frame => frame.after_key ? page([], false) : latest);
  await view.check(true);
  latest = { ...latest, next_key: null };
  await view.refresh();
  await view.check(false);
  // Message 1 was withdrawn. The new page proves 2 exists, not anything before 2.
  latest = page(history.slice(0, 50), true);
  await view.refresh();
  await view.check(false);
  const loaded = () => view.root.querySelectorAll('.thread-inner [data-transcript-key]').length;
  assert.equal(loaded(), 51);
  assert.equal(view.emptyNotice(), false);
  retryHistory(view.root).click();
  await tick();
  assert.deepEqual(view.calls.at(-1).after_key, retained);
  await view.check(false);
  assert.equal(loaded(), 51);
  assert.equal(view.emptyNotice(), true);
});

test('Status can retry a timed out second-page legacy probe after healthy polls', async t => {
  const history = rows(101);
  const retained = key(history[99]);
  let failed = false;
  const view = await open(t, frame => {
    const start = frame.after_key ? history.findIndex(row => row.subject_id === frame.after_key[1]) + 1 : 0;
    if (!failed && start === 100 && frame.limit === 1) {
      failed = true;
      throw new Error('Older lookup timed out');
    }
    return page(history.slice(start, start + (frame.limit || 50)));
  });
  await view.check(true);
  view.earlier().click();
  await tick();
  assert.ok(failed);
  await view.refresh();
  await view.refresh();
  await view.check(false);
  assert.equal(view.emptyNotice(), false);
  assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 100);
  const chip = view.root.querySelector('.thread-status-chip');
  chip.click();
  await tick();
  const before = view.calls.length;
  retryHistory(view.root.querySelector('.thread-status-panel')).click();
  await tick();
  assert.deepEqual(view.calls[before].after_key, retained);
  chip.click();
  await tick();
  await view.check(false);
  assert.equal(view.root.querySelectorAll('.thread-inner [data-transcript-key]').length, 101);
  assert.equal(view.emptyNotice(), true);
});

test('a refresh at the same boundary keeps the older page already in flight', async t => {
  assert.equal(wire.show.chat, undefined, 'this race requires a ledger-only thread');
  const history = rows(51);
  const oldest = { ...history[50], text: 'Only the continuation contains this message' };
  let finish;
  const pending = new Promise(resolve => { finish = resolve; });
  const view = await open(t, frame => frame.after_key ? pending : page(history.slice(0, 50), true));
  const visible = () => [...view.root.querySelectorAll('.thread-inner [data-transcript-key]')];
  const before = visible().map(row => row.dataset.transcriptKey);
  try {
    assert.equal(before.length, 50);
    await view.check(true);
    view.earlier().click();
    await tick();
    assert.deepEqual(view.calls.map(call => call.after_key ?? null), [null, key(history[49])]);
    await view.refresh();
    assert.deepEqual(view.calls.map(call => call.after_key ?? null), [null, key(history[49]), null]);
    assert.deepEqual(visible().map(row => row.dataset.transcriptKey), before);
  } finally {
    finish(page([oldest], false));
  }
  await tick();
  const after = visible();
  assert.equal(after.length, 51, 'matching refresh must not discard the pending older page');
  assert.ok(after[0].textContent.includes(oldest.text));
  assert.deepEqual(after.slice(1).map(row => row.dataset.transcriptKey), before);
  await view.check(false);
  assert.equal(view.calls.length, 3, 'one click loads the final row without another read');
});

// Use only the selected ledger. A merged source takes the separate full-range recheck path.
async function openFinishedLedger(t, show) {
  assert.equal(wire.show.chat, undefined);
  const threads = wire.list.threads.filter(row => row.thread_id === wire.show.thread_id);
  assert.equal(threads.length, 1);
  const history = rows(52);
  assert.equal(history[0].subject_stream, 'thread:' + wire.show.thread_id);
  const retained = key(history[50]);
  let filed = false;
  const view = await open(t, frame => {
    if (!frame.after_key) return page(history.slice(0, 50), true);
    if (filed && frame.after_key.every((part, i) => part === retained[i])) return page(history.slice(51), false);
    return page(history.slice(50, 51), filed);
  }, { show, list: { ...wire.list, threads } });
  view.earlier().click();
  await tick();
  assert.deepEqual(view.calls.map(call => call.after_key ?? null), [null, key(history[49])]);
  const visible = () => [...view.root.querySelectorAll('.thread-inner [data-transcript-key]')];
  assert.equal(visible().length, 51);
  await view.check(false);
  assert.equal(view.emptyNotice(), true, 'the second page established a finished timeline');
  return { view, visible, retained, fileOlder() { filed = true; } };
}

test('a detail timeout alone cannot invalidate a finished second page', async t => {
  let fail = false, timeouts = 0;
  const { view, visible } = await openFinishedLedger(t, () => {
    if (fail) {
      timeouts++;
      throw new Error('Thread detail timed out');
    }
    return wire.show;
  });
  const before = visible().map(row => row.dataset.transcriptKey);
  fail = true;
  await view.refresh();
  fail = false;
  assert.equal(timeouts, 1);
  assert.equal(view.calls.length, 2, 'no history read was attempted');
  assert.equal(view.emptyNotice(), true, 'a detail timeout must not turn a proven end into a history retry');
  await view.refresh();
  assert.deepEqual(view.calls.map(call => call.after_key ?? null).slice(2), [null]);
  assert.deepEqual(visible().map(row => row.dataset.transcriptKey), before);
  await view.check(false);
  assert.equal(view.emptyNotice(), true);
});

test('a plain thread revision can reopen a finished boundary below the refreshed page', async t => {
  let show = wire.show;
  const { view, visible, retained, fileOlder } = await openFinishedLedger(t, () => show);
  const before = visible().map(row => row.dataset.transcriptKey);
  fileOlder();
  show = { ...wire.show, revision: 'b'.repeat(64) };
  assert.notEqual(show.revision, wire.show.revision);
  await view.refresh();
  assert.deepEqual(view.calls.map(call => call.after_key ?? null).slice(2), [null]);
  assert.deepEqual(visible().map(row => row.dataset.transcriptKey), before);
  await view.check(false);
  assert.equal(view.emptyNotice(), false, 'a changed revision cannot silently keep a stale end');
  retryHistory(view.root).click();
  await tick();
  assert.equal(view.calls.length, 4);
  assert.deepEqual(view.calls.at(-1).after_key, retained);
  const after = visible();
  assert.equal(after.length, 52);
  assert.deepEqual(after.slice(1).map(row => row.dataset.transcriptKey), before);
  await view.check(false);
  assert.equal(view.emptyNotice(), true);
});
