'use strict';

// Catalog dashboards (hosted views and web-adapter boards) come from this host's
// private dashboard catalog at run time; the public bundle names none of them.
// The `.js` path bundles the loader here: the web build maps the bare
// `catalog_loader` to a classic-page global this page does not load. Loading
// it also sets that global for the hosted panel.
const catalogLoader = require('../dashboards/catalog_loader.js');

const API_ROOT = '/dashboards/private-api/';
// Only asset reads are available. Leave boards needing additional actions
// in the catalog but out of the menu.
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
      // `code` tells an open board whether a new catalog changes what it runs.
      : { id: board.id, name: board.name, kind: board.kind, code: JSON.stringify([catalog.libs, board.web, board.actions, board.poll_interval_ms]) });
}

// A board with a refresh interval reads its data as the classic shell's
// startDashboardPolling starts it: once at mount, then every interval, skipping a
// tick while a read is still out, and `update` with each answer that is not an
// error. The returned stop ends it, and a read still out when it stops never
// reaches the board. `mounted` holds the board's current `refs` and `mount()` mounts
// it afresh: a failed read (an error answer or a throw) leaves the loader's error
// card in place of the board, so the next read first empties the board's container
// (the loader's refs carry it), as a first mount finds it, then mounts the board
// again, and `mounted.refs` follows. A read that fails after a stop still counts, since the
// card is drawn all the same.
function startBoardData(board, mounted, mount, timers = globalThis) {
  if (typeof board.pollFn !== 'function' || !board.pollInterval) return () => {};
  let stopped = false, inFlight = false;
  async function poll() {
    if (stopped || inFlight) return;
    inFlight = true;
    let refs = mounted.refs;
    try {
      if (mounted.failed) {
        mounted.failed = false; board.unmount(refs); refs.container?.replaceChildren(); refs = mounted.refs = mount();
      }
      const data = await board.pollFn(refs);
      if (data?.error) { if (mounted.refs === refs) mounted.failed = true; }
      else if (!stopped && data) board.update(refs, data);
    } catch { if (mounted.refs === refs) mounted.failed = true; } finally { inFlight = false; }
  }
  void poll();
  const timer = timers.setInterval(poll, board.pollInterval);
  return () => { stopped = true; timers.clearInterval(timer); };
}

function unavailable(container) {
  container.textContent = 'Dashboard unavailable';
  container.dataset.boardState = 'unavailable';
  return null;
}

const ANSWER_LIMIT_MS = 60_000;
// Only a short reason in words is shown, never a code or a service's long text.
const notUpdated = reason => /^(?=.{1,60}$)[a-z',]+( [a-z',]+)+\.?$/i.test(reason) ? `Board not updated: ${reason}` : 'Board not updated.';

// The Web panel's loop: asks a mounted board, each turn counted from the end of the last; one nobody could see
// waits for `resume`. The board keeps what it shows when a request fails, so unlike `startBoardData` it asks for
// no error card. Only a board that did not load, or broke in `update`, shows one: its next turn mounts it again.
function pollBoard(board, mounted, mount, { canAsk, onNotice, timers }) {
  let timer = null, limit = null, waiting = false, stopped = false, failures = 0;
  const broken = () => mounted.refs.container?.dataset?.boardState === 'error';
  const next = () => { timer = timers.setInterval(ask, board.pollInterval); };
  const start = () => { void Promise.resolve(mounted.refs.ready).then(() => { if (!stopped) broken() ? next() : void ask(); }); };
  async function ask() {
    timers.clearInterval(timer);
    waiting = !canAsk();
    if (waiting || stopped) return;
    if (broken()) {
      board.unmount(mounted.refs); mounted.refs.container.replaceChildren(); mounted.refs = mount();
      start(); return;
    }
    const late = new Promise(resolve => { limit = setTimeout(resolve, ANSWER_LIMIT_MS, { error: 'no answer' }); });
    const reply = await Promise.race([board.pollFn(mounted.refs, { card: false }), late]).catch(error => ({ error: error?.message || 'failed' }));
    clearTimeout(limit);
    if (stopped) return;
    failures = reply && !reply.error ? 0 : failures + 1;
    if (!failures) board.update(mounted.refs, reply);
    onNotice(failures > 1 ? notUpdated(reply?.error) : '');
    next();
  }
  start();
  return { resume() { if (waiting) void ask(); }, stop() { stopped = true; clearTimeout(limit); timers.clearInterval(timer); onNotice(''); } };
}

// `state` is null when no catalog is configured. Entries mirror the loader's
// answer: it keeps its cached catalog through an outage and drops it when the host
// says the catalog is gone. A read that is not `ready` sets `failed`, so the menu
// can offer Retry; a read that throws keeps the current entries.
// Web-adapter boards mount through this one loader, which checks SRI, serves the
// versioned `/dashboards/private/<v>/` files and admits only the entry's own id.
function createHostedDashboards({ specId, loader = catalogLoader.createLoader(), onChange = () => {}, canAsk = () => true, onNotice = () => {}, timers = globalThis }) {
  let entries = [], adapters = new Map(), failed = false, reading = null, again = false, polling = null;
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
      .finally(() => { reading = null; onChange(); if (again) { again = false; void read(); } });
    return reading;
  }
  // A change that arrives during a read may not be in its answer: it queues one more read after it.
  function changed() { if (reading) again = true; else void read(); }
  return {
    read,
    // The catalog asset's update and removal frames, and a reconnect, read the catalog again,
    // so links become cards or ordinary messages without opening the menu.
    frame(frame) {
      if (!specId) return;
      if (frame?.type === '__reconnect' || frame?.connected === true) { changed(); return; }
      if ((frame?.type === 'asset.update' || frame?.type === 'asset.removed')
        && frame.asset_id === 'dashboard-catalog' && frame.spec_id === specId) changed();
    },
    resume: () => polling?.resume(),
    get state() { return specId ? { entries, failed } : null; },
    find: id => entries.find(entry => entry.id === id) || null,
    // `ctx` is { mode, width, target, onClose, onFullScreen }; the board also gets its private API base.
    mountAdapter(id, container, ctx = {}) {
      const board = adapters.get(id);
      if (!board) return unavailable(container);
      const mount = () => board.mount(container, { ...ctx, apiBase: API_ROOT + id + '/' });
      const mounted = { board, refs: mount() };
      polling = board.pollFn ? pollBoard(board, mounted, mount, { canAsk, onNotice, timers }) : null;
      return mounted;
    },
    unmountAdapter(mounted) { polling?.stop(); if (mounted) mounted.board.unmount(mounted.refs); },
  };
}

module.exports = { createHostedDashboards, hostedEntries, catalogEntries, startBoardData };
