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
  const mount = () => board.mount(root, { mode: 'embed', width: window.innerWidth, target: route.target?.path || [] });
  const mounted = { board, refs: mount() };
  // The data starts at load whatever visibilityState says (a web view may report hidden
  // while the page is on screen). It stops only on an event, a pagehide or the document
  // turning hidden, and starts again, with a read at once, when the app shows the kept
  // page or the document turns visible. An unloaded page (pagehide not persisted)
  // never returns: a later visit loads this entry again.
  let stop = () => {}, running = false, unloaded = false;
  const hide = () => { if (running) { running = false; stop(); } };
  const show = () => {
    if (running || unloaded) return;
    running = true; stop = startBoardData(board, mounted, mount, window);
  };
  show();
  window.addEventListener('pagehide', event => {
    hide();
    if (!event.persisted) { unloaded = true; board.unmount(mounted.refs); }
  });
  window.addEventListener('pageshow', event => { if (event.persisted) show(); });
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') show(); else hide(); });
  return mounted;
}

if (typeof window !== 'undefined' && window.document?.getElementById('app')) void mountEmbeddedDashboard(window);

module.exports = { mountEmbeddedDashboard };
