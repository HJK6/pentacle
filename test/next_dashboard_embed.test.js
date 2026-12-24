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
  const fetches = [], mounts = [], loaders = [];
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
        unmount: () => {} })) }),
    };
  };
  t.after(() => { catalogLoader.createLoader = real; });
  return { window: dom.window, fetches, mounts, loaders };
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
