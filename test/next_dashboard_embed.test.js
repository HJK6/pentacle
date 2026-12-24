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
