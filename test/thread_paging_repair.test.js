'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createFixtureReadAdapter } = require('../renderer/next/thread_read_session');
const { mountThreads } = require('../renderer/next/threads');
const flush = () => new Promise(resolve => setImmediate(resolve));
const key = r => [r.happened_at, r.subject_id, r.subject_kind, r.subject_stream];
const row = n => ({ subject_kind: 'direct_reply', subject_stream: 'fixture:lead', subject_id: String(n).padStart(4, '0'),
  entry_kind: 'direct_reply', happened_at: new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString(), author: 'fixture',
  opening_words: String(n), detail: '', source_missing: false, pointer: {}, full_text: true, text: String(n) });
const wire = entries => ({ type: 'thread_ledger.timeline.ok', paused: false, reached: {}, text: '', entries,
  next_key: entries.length ? key(entries.at(-1)) : null });
const item = { thread_id: 'a', title: 'A', state: 'open', canonical_thread_id: 'a', merged_into: null,
  filing: { home_lane: 'lane-a', color_key: 'blue' } };
function setup(t) {
  const dom = new JSDOM('<div id="root"></div>'); t.after(() => dom.window.close());
  const root = dom.window.document.querySelector('#root'); let latest = 70, session, view;
  const calls = [];
  const request = async p => {
    calls.push(p);
    if (p.type === 'thread_ledger.thread.list') return { type: 'thread_ledger.thread.list.ok', threads: [item] };
    if (p.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...item };
    const all = Array.from({ length: latest }, (_, i) => row(latest - i));
    const start = p.after_key ? all.findIndex(r => JSON.stringify(key(r)) === JSON.stringify(p.after_key)) + 1 : 0;
    return wire(all.slice(start, start + 50));
  };
  session = createFixtureReadAdapter({ request, getInventory: () => ({ inventory: { lanes: [{ lane_id: 'lane-a', title: 'Known lane' }] }, inventoryCurrent: true }),
    onChange: s => view?.update(s.list.map(x => x.id !== s.selected ? x : { ...x, ...(s.context || {}), history: s.history,
      hasOlder: s.started && s.nextKey !== null, loadingOlder: s.loading })) });
  view = mountThreads(root, { onSelect: id => id ? void session.select(id) : session.deselect(), onOlder: () => void session.loadOlder() });
  t.after(() => view.destroy());
  return { root, session, calls, setLatest: n => { latest = n; } };
}
test('mounted refresh bridges multiple disjoint pages and preserves lane and older paging', async t => {
  const f = setup(t); await f.session.loadList();
  f.root.querySelector('[aria-label="Open A"]').click(); await flush();
  f.setLatest(185); await f.session.refreshLatest();
  let ids = f.session.snapshot().history.map(x => +x.text);
  assert.deepEqual(ids, Array.from({ length: 165 }, (_, i) => i + 21));
  assert.equal(new Set(ids).size, ids.length);
  f.root.querySelector('.threads-older').click(); await flush();
  ids = f.session.snapshot().history.map(x => +x.text);
  assert.deepEqual(ids, Array.from({ length: 185 }, (_, i) => i + 1));
  assert.ok(f.calls.filter(x => x.after_key).length >= 3);
});
test('mounted history retains an up-thread position on append and prepends, and follows a pinned tail', async t => {
  const f = setup(t); await f.session.loadList(); f.root.querySelector('[aria-label="Open A"]').click(); await flush();
  const h = f.root.querySelector('.threads-history');
  Object.defineProperty(h, 'clientHeight', { configurable: true, value: 100 });
  Object.defineProperty(h, 'scrollHeight', { configurable: true, get: () => h.querySelectorAll('.threads-entry').length * 10 });
  h.scrollTop = 40; f.setLatest(71); await f.session.refreshLatest();
  assert.equal(h.scrollTop, 40, 'append must not shift a reader away from the same content');
  f.root.querySelector('.threads-older').click(); await flush();
  assert.equal(h.scrollTop, 240, 'prepending twenty older rows keeps the anchor');
  h.scrollTop = h.scrollHeight - h.clientHeight; f.setLatest(72); await f.session.refreshLatest();
  assert.equal(h.scrollTop, h.scrollHeight - h.clientHeight, 'tail follows the new message');
});

test('mounted selection resolves its lane using the current inventory', async t => {
  const f = setup(t); await f.session.loadList(); f.root.querySelector('[aria-label="Open A"]').click(); await flush();
  assert.equal(f.root.querySelector('.next-chat-model').textContent, 'Known lane');
});

test('a refresh waits for an in-flight initial page and bridges from it', async () => {
  let finishInitial, latest = 70, calls = 0;
  const session = createFixtureReadAdapter({ request: async p => {
    if (p.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...item };
    calls++;
    if (calls === 1) return new Promise(resolve => { finishInitial = resolve; });
    const all = Array.from({ length: latest }, (_, i) => row(latest - i));
    const start = p.after_key ? all.findIndex(r => JSON.stringify(key(r)) === JSON.stringify(p.after_key)) + 1 : 0;
    return wire(all.slice(start, start + 50));
  } });
  const selecting = session.select('a'); await flush(); latest = 185;
  const refreshing = session.refreshLatest(); await flush();
  assert.equal(calls, 1);
  finishInitial(wire(Array.from({ length: 50 }, (_, i) => row(70 - i))));
  await selecting; await refreshing;
  assert.deepEqual(session.snapshot().history.map(x => +x.text), Array.from({ length: 165 }, (_, i) => i + 21));
});

test('a selection change discards an in-flight bridge', async () => {
  let release;
  const session = createFixtureReadAdapter({ request: async p => {
    if (p.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...item, thread_id: p.thread_id, canonical_thread_id: p.thread_id };
    if (p.thread === 'b') return wire([row(1)]);
    if (p.after_key) return new Promise(resolve => { release = resolve; });
    return wire(Array.from({ length: 50 }, (_, i) => row((release === null ? 185 : 70) - i)));
  } });
  await session.select('a'); release = null;
  const pending = session.refreshLatest(); await flush();
  assert.equal(typeof release, 'function');
  await session.select('b'); release(wire([row(70)])); await pending;
  assert.equal(session.snapshot().selected, 'b');
  assert.deepEqual(session.snapshot().history.map(x => x.text), ['1']);
});

test('a superseded refresh cannot restore an obsolete projection over newer history', async () => {
  let resolveOld, reads = 0;
  const session = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...item };
    reads++;
    if (reads === 2) return new Promise(resolve => { resolveOld = resolve; });
    if (reads === 3) return wire([row(10), { ...row(9), text: 'Current answer' }]);
    return wire([row(9)]);
  } });
  await session.select('a');
  const originalCursor = session.snapshot().nextKey;
  const slow = session.refreshLatest();
  await flush();
  await session.refreshLatest();
  resolveOld(wire([{ ...row(9), text: 'Old projection' }]));
  await slow;
  assert.deepEqual(session.snapshot().history.map(entry => entry.text), ['Current answer', '10']);
  assert.deepEqual(session.snapshot().nextKey, originalCursor);
});

test('keyed mounted transcript keeps the visible row through a simultaneous prepend and append', t => {
  const dom = new JSDOM('<div id="root"></div>'); t.after(() => dom.window.close());
  const root = dom.window.document.querySelector('#root');
  const make = n => ({ identity: ['reply', 'stream', String(n)], text: String(n) });
  const data = list => [{ id: 'a', title: 'A', history: list.map(make) }];
  const view = mountThreads(root, { renderHistory(host, entries) {
    host.replaceChildren(...entries.map(entry => {
      const node = dom.window.document.createElement('div');
      node.setAttribute('data-transcript-key', JSON.stringify(['fixture', JSON.stringify(entry.identity)]));
      node.textContent = entry.text;
      node.getBoundingClientRect = () => {
        const h = root.querySelector('.threads-history');
        const index = [...host.children].indexOf(node);
        const top = index * 20 - h.scrollTop;
        return { top, bottom: top + 20 };
      };
      return node;
    }));
  } });
  t.after(() => view.destroy()); view.update(data([1, 2, 3, 4, 5, 6, 7, 8]));
  root.querySelector('[aria-label="Open A"]').click();
  const h = root.querySelector('.threads-history');
  Object.defineProperty(h, 'clientHeight', { value: 60 });
  Object.defineProperty(h, 'scrollHeight', { get: () => h.querySelector('.thread-inner').children.length * 20 });
  h.getBoundingClientRect = () => ({ top: 0, bottom: 60 });
  h.scrollTop = 40;
  view.update(data([0, 1, 2, 3, 4, 5, 6, 7, 8, 9]));
  assert.equal(h.scrollTop, 60);
});

test('first refresh from empty history retains the cursor to earlier arrivals', async t => {
  const f = setup(t);
  f.setLatest(0);
  await f.session.loadList();
  f.root.querySelector('[aria-label="Open A"]').click();
  await flush();
  assert.deepEqual(f.session.snapshot().history, []);
  f.setLatest(71);
  await f.session.refreshLatest();
  assert.equal(f.session.snapshot().history.length, 50);
  const older = f.root.querySelector('.threads-older');
  assert.equal(older.hidden, false);
  older.click();
  await flush();
  assert.deepEqual(f.calls.at(-1).after_key, key(row(22)));
  assert.deepEqual(f.session.snapshot().history.map(e => +e.text), Array.from({ length: 71 }, (_, i) => i + 1));
});
