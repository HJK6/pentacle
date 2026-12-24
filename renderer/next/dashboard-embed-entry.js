'use strict';

// The app's page for one catalog board: the named web-adapter alone, full window,
// in the cosmic theme. The host resolved the board from its live catalog
// (server/dashboard_embed.js); the shell's own loader checks every file's hash.
const catalogLoader = require('../dashboards/catalog_loader.js');
const { parseDashboardEmbedRoute } = require('../../lib/dashboard_embed_routes.cjs');
const { startBoardData } = require('./hosted_dashboards.js');

function unavailable(root) {
  root.textContent = 'Dashboard unavailable';
  root.dataset.boardState = 'unavailable';
}

async function mountEmbeddedDashboard(window) {
  const { document } = window;
  document.documentElement.dataset.theme = 'cosmic';
  const root = document.getElementById('app');
  const route = parseDashboardEmbedRoute(window.location.pathname + window.location.search + window.location.hash);
  if (!route) { unavailable(root); return null; }
  let catalog;
  try {
    const reply = await window.fetch('/api/dashboard-embed/' + route.dashboard, { credentials: 'same-origin', cache: 'no-store' });
    catalog = reply.ok ? (await reply.json()).catalog : null;
  } catch { catalog = null; }
  if (!catalog) { unavailable(root); return null; }
  // No daemon bridge: the loader reads the one-board catalog the host gave this page.
  const cc = {
    assetList: async () => ({ assets: [{ content_type: 'dashboard-catalog', asset_id: 'dashboard-catalog', stream_id: 'embed' }] }),
    assetGet: async () => ({ asset: { body: catalog } }),
  };
  const loader = catalogLoader.createLoader({ root: window, cc, storage: null });
  const result = await loader.refresh('dashboard-embed');
  const board = result?.status === 'ready' && loader.merge(result, [], {}).boards.find(entry => entry.id === route.dashboard);
  if (!board || board.kind !== 'web-adapter') { unavailable(root); return null; }
  const refs = board.mount(root, { mode: 'embed', width: window.innerWidth, target: route.target?.path || [] });
  const stop = startBoardData(board, refs, window);
  window.addEventListener('pagehide', event => { if (!event.persisted) { stop(); board.unmount(refs); } });
  return { board, refs };
}

if (typeof window !== 'undefined' && window.document?.getElementById('app')) void mountEmbeddedDashboard(window);

module.exports = { mountEmbeddedDashboard };
