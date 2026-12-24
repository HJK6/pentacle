'use strict';
// The app's page for one catalog board mounts that web-adapter alone, with no daemon bridge.
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const catalogLoader = require('../renderer/dashboards/catalog_loader.js');
const { mountEmbeddedDashboard } = require('../renderer/next/dashboard-embed-entry.js');
const fixture = require('../pentacle-chat-core/tests/fixtures/dashboard_links_v2.json');
const { parseDashboardEmbedRoute } = require('../lib/dashboard_embed_routes.cjs');
const { buildDashboardEmbedPath, parseDashboardEmbedPath } = require('../pentacle-chat-core/src/services/dashboardLinks.ts');
const { adapterCatalog, fixtureAdapter, handTimers } = require('./fixtures/web_adapter_support');

const board = { id: 'fixture-adapter', name: 'Fixture Adapter', kind: 'web-adapter', web: { script: 'web/fixture.js', sha256: 'a'.repeat(64) } };

function page(t, url, reply) {
  const dom = new JSDOM('<main id="app"></main>', { url: 'https://pentacle.example.ts.net' + url, pretendToBeVisual: true });
  t.after(() => dom.window.close());
  const fetches = [], mounts = [], loaders = [], polls = [], updates = [];
  dom.window.fetch = async (...args) => { fetches.push(args); return reply; };
  const real = catalogLoader.createLoader;
  catalogLoader.createLoader = options => {
    loaders.push(options);
    return {
      async refresh(spec) {
        const list = await options.cc.assetList({ spec_id: spec });
        const got = await options.cc.assetGet({ ...list.assets[0], spec_id: spec });
        catalogLoader.validateCatalog(got.asset.body);
        return { status: 'ready', catalog: got.asset.body };
      },
      merge: result => ({ errors: [], boards: result.catalog.boards.map(entry => ({ ...entry,
        mount: (container, ctx) => { mounts.push(ctx); container.dataset.boardState = 'ready'; return { id: entry.id }; },
        unmount: () => {},
        // As the loader wraps a board with a refresh interval.
        ...(entry.poll_interval_ms ? { pollInterval: entry.poll_interval_ms,
          pollFn: async refs => { polls.push(refs); return { reading: polls.length }; },
          update: (refs, value) => { updates.push(value); } } : {}) })) }),
    };
  };
  t.after(() => { catalogLoader.createLoader = real; });
  return { window: dom.window, fetches, mounts, loaders, polls, updates };
}

const catalog = { ...require('./fixtures/dashboard_catalog/catalog_cases.json').valid[0].catalog, boards: [board] };
const ok = { ok: true, json: async () => ({ catalog }) };

for (const [url, target] of [['/next/embed/dashboard/fixture-adapter', []],
  ['/next/embed/dashboard/fixture-adapter/project', ['project']],
  ['/next/embed/dashboard/fixture-adapter/project/item/view', ['project', 'item', 'view']]]) {
  test('the embed page mounts the named adapter alone in embed mode with its target: ' + url, async t => {
    const s = page(t, url, ok);
    s.window.innerWidth = 390;
    await mountEmbeddedDashboard(s.window);
    assert.equal(s.window.document.documentElement.dataset.theme, 'cosmic');
    assert.deepEqual(s.fetches.map(([path]) => path), ['/api/dashboard-embed/fixture-adapter']);
    assert.equal(s.mounts.length, 1);
    assert.equal(s.mounts[0].mode, 'embed');
    assert.equal(s.mounts[0].width, 390);
    assert.equal(JSON.stringify(s.mounts[0].target), JSON.stringify(target));
    // No bridge to the daemon: the loader's only source is the host's one-board catalog.
    assert.equal(s.loaders[0].storage, null);
    assert.equal(s.window.cc, undefined);
  });
}

test('the embed page asks a board with a refresh interval for its data at mount and again after each interval', async t => {
  const polled = { ...board, poll_interval_ms: 30000 };
  const s = page(t, '/next/embed/dashboard/fixture-adapter', { ok: true, json: async () => ({ catalog: { ...catalog, boards: [polled] } }) });
  const timers = [], cleared = [];
  s.window.setInterval = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
  s.window.clearInterval = id => { cleared.push(id); };
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const mounted = await mountEmbeddedDashboard(s.window);
  await flush();
  assert.equal(s.polls.length, 1, 'asked for data at mount');
  assert.equal(s.polls[0], mounted.refs);
  assert.deepEqual(s.updates, [{ reading: 1 }]);
  assert.deepEqual(timers.map(timer => timer.ms), [30000]);
  timers[0].fn();
  await flush();
  assert.equal(s.polls.length, 2, 'asked again after the interval');
  assert.deepEqual(s.updates, [{ reading: 1 }, { reading: 2 }]);
  s.window.dispatchEvent(new s.window.Event('pagehide'));
  assert.deepEqual(cleared, [1]);
  timers[0].fn();
  await flush();
  assert.equal(s.polls.length, 2, 'nothing polls after the page is hidden');
});

test('a page the app hides and shows again stops its data while hidden and reads at once on return, with one interval', async t => {
  const polled = { ...board, poll_interval_ms: 30000 };
  const s = page(t, '/next/embed/dashboard/fixture-adapter', { ok: true, json: async () => ({ catalog: { ...catalog, boards: [polled] } }) });
  const active = new Map();
  let next = 0, visibility = 'visible', unmounts = 0;
  s.window.setInterval = (fn, ms) => { active.set(++next, { fn, ms }); return next; };
  s.window.clearInterval = id => { active.delete(id); };
  Object.defineProperty(s.window.document, 'visibilityState', { configurable: true, get: () => visibility });
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const send = (type, persisted) => s.window.dispatchEvent(Object.assign(new s.window.Event(type), { persisted }));
  const visible = state => { visibility = state; s.window.document.dispatchEvent(new s.window.Event('visibilitychange')); };
  const mounted = await mountEmbeddedDashboard(s.window);
  const unmount = mounted.board.unmount;
  mounted.board.unmount = refs => { unmounts++; unmount(refs); };
  await flush();
  assert.equal(s.polls.length, 1);
  // Kept by the web view: hidden, then shown again.
  send('pagehide', true);
  assert.equal(active.size, 0, 'a kept page stops its interval');
  send('pageshow', true);
  await flush();
  assert.equal(s.polls.length, 2, 'shown again: one read at once');
  assert.deepEqual([...active.values()].map(timer => timer.ms), [30000], 'then one interval');
  // The document hidden and visible again, as a web view reports a paused app.
  visible('hidden');
  assert.equal(active.size, 0, 'hidden stops the interval');
  visible('visible');
  send('pageshow', true);
  await flush();
  assert.equal(s.polls.length, 3, 'visible again: one read at once, even when pageshow comes too');
  assert.equal(active.size, 1, 'and one interval');
  [...active.values()][0].fn();
  await flush();
  assert.equal(s.polls.length, 4);
  assert.deepEqual(s.updates.map(value => value.reading), [1, 2, 3, 4]);
  assert.equal(unmounts, 0, 'a kept page keeps its board');
  // Unloaded: the board goes, and nothing starts again.
  send('pagehide', false);
  send('pageshow', true);
  visible('visible');
  await flush();
  assert.equal(unmounts, 1);
  assert.equal(active.size, 0);
  assert.equal(s.polls.length, 4);
});

test('a page loaded while hidden still reads at once with one interval, and only a hidden event stops it until a visible event or a kept page shown again', async t => {
  const polled = { ...board, poll_interval_ms: 30000 };
  const s = page(t, '/next/embed/dashboard/fixture-adapter', { ok: true, json: async () => ({ catalog: { ...catalog, boards: [polled] } }) });
  const timers = handTimers();
  let visibility = 'hidden';
  Object.assign(s.window, { setInterval: timers.setInterval, clearInterval: timers.clearInterval });
  Object.defineProperty(s.window.document, 'visibilityState', { configurable: true, get: () => visibility });
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const send = (type, persisted) => s.window.dispatchEvent(Object.assign(new s.window.Event(type), { persisted }));
  const visible = state => { visibility = state; s.window.document.dispatchEvent(new s.window.Event('visibilitychange')); };
  // A web view may report hidden while the page is on screen: the state alone never holds the data back.
  await mountEmbeddedDashboard(s.window);
  await flush();
  assert.equal(s.polls.length, 1, 'hidden at load: one read at once');
  assert.equal(timers.active.size, 1, 'and its one interval');
  send('pageshow', true);
  await flush();
  assert.equal(s.polls.length, 1, 'a pageshow while it runs adds nothing');
  assert.equal(timers.active.size, 1);
  visible('hidden');
  assert.equal(timers.active.size, 0, 'a hidden event stops it');
  visible('visible');
  await flush();
  assert.equal(s.polls.length, 2, 'a visible event: one read at once');
  assert.equal(timers.active.size, 1, 'and one interval');
  send('pagehide', true);
  assert.equal(timers.active.size, 0);
  visibility = 'hidden';
  send('pageshow', true);
  await flush();
  assert.equal(s.polls.length, 3, 'a kept page shown again starts it, whatever the state says');
  assert.equal(timers.active.size, 1);
});

test('through the real loader a failed read keeps the card, the next read mounts the board again and draws, and leaving unmounts the board mounted then', async t => {
  const dom = new JSDOM('<main id="app"></main>', { url: 'https://pentacle.example.ts.net/next/embed/dashboard/example-board', pretendToBeVisual: true });
  t.after(() => dom.window.close());
  const { window } = dom, root = window.document.getElementById('app'), timers = handTimers();
  let cutOff;
  const adapter = fixtureAdapter(window, [{ error: 'synthetic outage' }, new Error('synthetic throw'), { reading: 'fixture reading' },
    new Promise(resolve => { cutOff = resolve; }), { reading: 'fixture reading after return' }]);
  Object.assign(window, { setInterval: timers.setInterval, clearInterval: timers.clearInterval,
    fetch: async () => ({ ok: true, json: async () => ({ catalog: adapterCatalog }) }) });
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const alert = () => root.querySelector('[role="alert"]')?.textContent ?? null;
  const mounted = await mountEmbeddedDashboard(window);
  await flush();
  assert.equal(alert(), 'Board failed to load: synthetic outage');
  timers.tick();
  await flush();
  assert.equal(alert(), 'Board failed to load: synthetic throw', 'reads that keep failing keep the card');
  assert.equal(adapter.mounts.length, 2, 'one new try per interval');
  timers.tick();
  await flush();
  assert.equal(alert(), null);
  assert.equal(root.querySelector('output').textContent, 'fixture reading', 'the next good answer is drawn');
  assert.equal(root.dataset.boardState, 'ready');
  assert.deepEqual(adapter.updates, [{ reading: 'fixture reading' }]);
  assert.equal(timers.active.size, 1, 'never a second interval');
  assert.equal(mounted.refs.inner, adapter.mounts[2], 'the returned refs follow the new mount');
  // A read out when the app hides the page fails after it hid: the card is drawn, and the return mounts the board again.
  const send = (type, persisted) => window.dispatchEvent(Object.assign(new window.Event(type), { persisted }));
  timers.tick();
  send('pagehide', true);
  cutOff({ error: 'synthetic cut off' });
  await flush();
  assert.equal(alert(), 'Board failed to load: synthetic cut off');
  send('pageshow', true);
  await flush();
  assert.equal(root.querySelector('output').textContent, 'fixture reading after return');
  assert.equal(adapter.mounts.length, 4);
  assert.equal(timers.active.size, 1);
  send('pagehide', false);
  assert.equal(adapter.unmounts.at(-1), adapter.mounts[3], 'leaving unmounts the board mounted then');
  assert.equal(adapter.unmounts.length, 4);
  assert.equal(timers.active.size, 0);
});

test('on the embed page a tick while a read is out reads nothing, and the first one after the answer reads again', async t => {
  const dom = new JSDOM('<main id="app"></main>', { url: 'https://pentacle.example.ts.net/next/embed/dashboard/example-board', pretendToBeVisual: true });
  t.after(() => dom.window.close());
  const { window } = dom, root = window.document.getElementById('app'), timers = handTimers();
  let release;
  const adapter = fixtureAdapter(window, [new Promise(resolve => { release = resolve; }), { reading: 'second reading' }]);
  Object.assign(window, { setInterval: timers.setInterval, clearInterval: timers.clearInterval,
    fetch: async () => ({ ok: true, json: async () => ({ catalog: adapterCatalog }) }) });
  const flush = () => new Promise(resolve => setImmediate(resolve));
  await mountEmbeddedDashboard(window);
  await flush();
  assert.equal(adapter.reads, 1);
  timers.tick();
  timers.tick();
  await flush();
  assert.equal(adapter.reads, 1, 'a slow read stays the only one');
  release({ reading: 'first reading' });
  await flush();
  assert.equal(root.querySelector('output').textContent, 'first reading');
  timers.tick();
  await flush();
  assert.equal(adapter.reads, 2);
  assert.equal(root.querySelector('output').textContent, 'second reading');
  assert.equal(timers.active.size, 1);
});

test('on the embed page a board mounted again after a failed read meets an empty container, even when its adapter appends', async t => {
  const dom = new JSDOM('<main id="app"></main>', { url: 'https://pentacle.example.ts.net/next/embed/dashboard/example-board', pretendToBeVisual: true });
  t.after(() => dom.window.close());
  const { window } = dom, root = window.document.getElementById('app'), timers = handTimers();
  fixtureAdapter(window, [{ error: 'synthetic outage' }, { reading: 'fixture reading' }], { append: true });
  Object.assign(window, { setInterval: timers.setInterval, clearInterval: timers.clearInterval,
    fetch: async () => ({ ok: true, json: async () => ({ catalog: adapterCatalog }) }) });
  const flush = () => new Promise(resolve => setImmediate(resolve));
  await mountEmbeddedDashboard(window);
  await flush();
  assert.equal(root.querySelectorAll('[role="alert"]').length, 1);
  timers.tick();
  await flush();
  assert.equal(root.querySelectorAll('[role="alert"]').length, 0, 'the card is gone');
  assert.deepEqual([...root.children].map(node => [node.tagName, node.textContent]), [['OUTPUT', 'fixture reading']], 'the value is on the page exactly once');
});

for (const [name, url, reply] of [
  ['refused entry', '/next/embed/dashboard/fixture-adapter', { ok: false, json: async () => ({}) }],
  ['unreadable address', '/next/embed/dashboard/fixture-adapter/a/b/c/d', ok],
  ['another board in the entry', '/next/embed/dashboard/fixture-other', ok],
]) {
  test('the embed page shows Dashboard unavailable for a ' + name, async t => {
    const s = page(t, url, reply);
    await mountEmbeddedDashboard(s.window);
    assert.equal(s.mounts.length, 0);
    assert.equal(s.window.document.getElementById('app').textContent, 'Dashboard unavailable');
  });
}

test('the host reads embed addresses exactly as the shared core writes and reads them', () => {
  for (const item of fixture.embed_paths) {
    assert.deepEqual(parseDashboardEmbedRoute(item.path), item.parsed, item.name);
    assert.equal(buildDashboardEmbedPath(item.dashboard, item.target), item.path, item.name);
  }
  for (const item of fixture.rejected_embed_paths) {
    assert.equal(parseDashboardEmbedRoute(item.path), null, item.name);
    assert.equal(parseDashboardEmbedPath(item.path), null, item.name);
  }
  for (const item of fixture.event_cases.filter(item => item.embed_path)) {
    assert.deepEqual(parseDashboardEmbedRoute(item.embed_path), parseDashboardEmbedPath(item.embed_path), item.name);
  }
});
