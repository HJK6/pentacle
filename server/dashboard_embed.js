'use strict';

// ── The app's page for one catalog board ────────────────────────────────────
// GET /next/embed/dashboard/<id>[/<segment>]{0,3}  the page (next/dashboard-embed.html)
// GET /api/dashboard-embed/<id>                     the board's catalog entry
//
// Only on an identity host, only GET, only for the operator viewer, and only for a
// visible web-adapter board that needs no host actions in the live catalog. Every
// other case answers 404, as private files do. The page has no bridge to the
// daemon: this host reads the live catalog and gives the page a one-board catalog
// (version, package, libs, script, style and hashes), which the page loads through
// the shell's own catalog loader with its integrity checks.

const { PAGE_PREFIX, isBoardId, parseDashboardEmbedRoute } = require('../lib/dashboard_embed_routes.cjs');
const { validateCatalog } = require('../renderer/dashboards/catalog_loader.js');

const PAGE_FILE = '/next/dashboard-embed.html';
const ENTRY_PREFIX = '/api/dashboard-embed/';
const NO_STORE = { 'cache-control': 'no-store' };

/** The table in docs/chat_protocol.md: only an adapter with no host actions has an embed page. */
const embeddable = board => board?.kind === 'web-adapter' && board.visible !== false && !(board.actions || []).length;

function createDashboardEmbedRoute({ specId, client, enabled, isOperator, servePage }) {
  function matches(rawPath) {
    return rawPath === PAGE_PREFIX.slice(0, -1) || rawPath.startsWith(PAGE_PREFIX) || rawPath === PAGE_FILE
      || rawPath === ENTRY_PREFIX.slice(0, -1) || rawPath.startsWith(ENTRY_PREFIX);
  }

  // A fresh read of the live catalog each time, so a board that leaves it answers 404 at once.
  async function oneBoardCatalog(id) {
    if (!specId || !client) return null;
    const list = await client.assetList({ spec_id: specId });
    const rows = list?.ok === false ? null : list?.assets || list?.result?.assets;
    const record = Array.isArray(rows) && rows.find(row => row?.content_type === 'dashboard-catalog' && row.asset_id === 'dashboard-catalog');
    if (!record?.stream_id) return null;
    const got = await client.assetGet({ stream_id: record.stream_id, asset_id: record.asset_id, spec_id: specId });
    const body = got?.ok === false ? undefined : (got?.asset || got?.result?.asset)?.body;
    const catalog = typeof body === 'string' ? JSON.parse(body) : body;
    validateCatalog(catalog);
    const board = catalog.boards.find(entry => entry.id === id);
    return embeddable(board) ? { ...catalog, boards: [board] } : null;
  }

  async function handle(req, res, rawPath, viewer) {
    const notFound = () => { if (!res.headersSent) res.writeHead(404, { 'content-type': 'text/plain; charset=utf-8', ...NO_STORE }).end('not found'); };
    if (!enabled || req.method !== 'GET' || !isOperator(viewer) || /[?#]/.test(req.url)) return notFound();
    const entry = rawPath.startsWith(ENTRY_PREFIX) ? rawPath.slice(ENTRY_PREFIX.length) : null;
    const id = entry !== null ? (isBoardId(entry) ? entry : null) : parseDashboardEmbedRoute(rawPath)?.dashboard;
    if (!id) return notFound();
    let catalog;
    try { catalog = await oneBoardCatalog(id); } catch { catalog = null; }
    if (!catalog) return notFound();
    if (entry === null) { servePage(res, PAGE_FILE); return; }
    res.writeHead(200, { 'content-type': 'application/json; charset=utf-8', ...NO_STORE }).end(JSON.stringify({ catalog }));
  }

  return { matches, handle };
}

module.exports = { createDashboardEmbedRoute, embeddable, PAGE_FILE, ENTRY_PREFIX };
