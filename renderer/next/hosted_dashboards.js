'use strict';

// Catalog dashboards (hosted views and web-adapter boards) come from this host's
// private dashboard catalog at run time; the public bundle names none of them.
// The `.js` path bundles the loader here: the web build maps the bare
// `catalog_loader` to a classic-page global this page does not load. Loading
// it also sets that global for the hosted panel.
const catalogLoader = require('../dashboards/catalog_loader.js');

const API_ROOT = '/dashboards/private-api/';
// Host actions the new web can grant: the daemon asset reads. Boards that need
// host context only the classic page supplies (household, lanes, navigation)
// stay on /legacy/.
const NEXT_ACTIONS = new Set(['assetList', 'assetGet']);
const runsHere = board => board.kind === 'hosted-view' || (board.actions || []).every(action => NEXT_ACTIONS.has(action));

function hostedEntries(catalog) {
  return catalogEntries(catalog).filter(entry => entry.kind === 'hosted-view');
}

// The menu's catalog rows: visible hosted views and the web-adapter boards the
// new web can host, in catalog order.
function catalogEntries(catalog) {
  return (catalog?.boards || [])
    .filter(board => (board.kind === 'hosted-view' || board.kind === 'web-adapter') && board.visible !== false && runsHere(board))
    .map(board => board.kind === 'hosted-view'
      ? { id: board.id, name: board.name, kind: board.kind, url: board.hosted.url }
      : { id: board.id, name: board.name, kind: board.kind });
}

function unavailable(container) {
  container.textContent = 'Dashboard unavailable';
  container.dataset.boardState = 'unavailable';
  return null;
}

// `state` is null when no catalog is configured. Entries mirror the loader's
// answer: it keeps its cached catalog through an outage and drops it when the host
// says the catalog is gone. A read that is not `ready` sets `failed`, so the menu
// can offer Retry; a read that throws keeps the current entries.
// Web-adapter boards mount through this one loader, which checks SRI, serves the
// versioned `/dashboards/private/<v>/` files and admits only the entry's own id.
function createHostedDashboards({ specId, loader = catalogLoader.createLoader(), onChange = () => {} }) {
  let entries = [], adapters = new Map(), failed = false, reading = null;
  function read() {
    if (!specId) return Promise.resolve();
    if (reading) return reading;
    reading = Promise.resolve()
      .then(() => loader.refresh(specId))
      .then(result => {
        if (result?.status === 'superseded') return;
        entries = catalogEntries(result?.catalog);
        adapters = new Map((loader.merge?.(result || {}, [], {}).boards || [])
          .filter(board => board.kind === 'web-adapter' && runsHere(board)).map(board => [board.id, board]));
        failed = result?.status !== 'ready';
      }, () => { failed = true; })
      .finally(() => { reading = null; onChange(); });
    return reading;
  }
  return {
    read,
    get state() { return specId ? { entries, failed } : null; },
    find: id => entries.find(entry => entry.id === id) || null,
    // `ctx` is { mode, width, onClose, onFullScreen }; the board also gets its private API base.
    mountAdapter(id, container, ctx = {}) {
      const board = adapters.get(id);
      if (!board) return unavailable(container);
      return { board, refs: board.mount(container, { ...ctx, apiBase: API_ROOT + id + '/' }) };
    },
    unmountAdapter(mounted) { if (mounted) mounted.board.unmount(mounted.refs); },
  };
}

module.exports = { createHostedDashboards, hostedEntries, catalogEntries };
