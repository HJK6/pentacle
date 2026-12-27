'use strict';

// The real Web entry with one open catalog board: it is asked at its catalog's rate and follows a new catalog.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { createRequire } = require('node:module');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const entry = require.resolve('../renderer/next/entry');
const entryRequire = createRequire(entry);
const laneCore = require('../pentacle-chat-core/src/services/workLanes.ts');
const loaderApi = require('../renderer/dashboards/catalog_loader');
const hosted = require('../renderer/next/hosted_dashboards');
const cases = require('./fixtures/dashboard_catalog/catalog_cases.json');

const SPEC = 'example__catalog';
const flush = async (turns = 10) => { for (let i = 0; i < turns; i += 1) await new Promise(resolve => setImmediate(resolve)); };
// The shared fixture's catalog; a version changes the bytes of its board as a release does.
function catalog(version) {
  const next = JSON.parse(JSON.stringify(cases.valid[0].catalog));
  next.catalog_version = version;
  next.boards[1].web.sha256 = Buffer.from(version).toString('hex').padEnd(64, '0').slice(0, 64);
  return next;
}
const V1 = '0.1.0+aaaaaaa', V2 = '0.1.1+bbbbbbb';
const INTERVAL = catalog(V1).boards[1].poll_interval_ms;

// `board0` replaces parts of the fixture board before it is opened.
async function openBoard(t, board0 = {}) {
  const dom = new JSDOM('<main id="app"></main>', { url: 'https://fixture.invalid/next/', runScripts: 'outside-only', pretendToBeVisual: true });
  const { window } = dom;
  // The page's own timers are real ones: closing it can only clear them once the mock is gone.
  t.after(() => { t.mock.timers.reset(); window.close(); });
  window.innerWidth = 1440;
  window.Map = Map;
  window.fetch = async () => { throw new Error('offline page makes no network requests'); };
  window.requestAnimationFrame = fn => setImmediate(fn);
  window.ResizeObserver = class { observe() {} disconnect() {} };
  window.HTMLElement.prototype.setPointerCapture = function () {};
  window.HTMLElement.prototype.hasPointerCapture = () => false;
  window.__PENTACLE_CONFIG__ = { dashboards: { catalogSpecId: SPEC } };
  class Term { loadAddon() {} open() {} attachCustomKeyEventHandler() {} onData() {} write() {} dispose() {} }
  class Addon { fit() {} onContextLoss() {} }
  const rows = [{ stream_id: 'fixture:assistant', title: 'Assistant', visibility: 'default', session_kind: 'assistant_composite' }];
  window.PentacleChatCore = { ...laneCore, MAX_CHAT_ATTACHMENTS: 5 };
  const sharedView = require('./fixtures/shared_chat_view.cjs').installSharedChatView(window);
  window.PentacleChatView = { replaceTranscriptHtml: sharedView.replaceTranscriptHtml,
    renderTranscriptTimelineHtml: id => `<p>Transcript for ${id}</p>`, hydrateFileAttachments: async () => {} };
  window.PentacleChatStore = {
    getState: () => ({ sessions: rows, drafts: {} }), getLimits: () => [], subscribe() {}, getTurnPhase: () => 'idle',
    getTurnState: () => ({ phase: 'idle' }), getWorkingElapsedMs: () => null, canSendQueuedNow: () => false,
    selectSessionDetail: id => ({ transcriptItems: [{ id: 'row' }], toString: () => id }), applyFrame() {}, setFocusedChatStreams() {}, sendTurn() {},
  };
  const server = { version: V1, frames: [], reads: 0, open: true, hold: null, body: () => JSON.stringify(catalog(server.version)) };
  window.cc = {
    getChatStreamState: async () => ({ connected: true, sessions: rows }), promptList: async () => ({ ok: true, questions: [] }),
    onChatStreamFrame(fn) { server.frames.push(fn); }, onPtyData() {}, requestStreamEvents: async () => ({ ok: true }),
    chatSpawnCatalog: async () => ({ ok: false }), getBuild: async () => null,
    onDisconnect(fn) { server.disconnect = fn; }, onReconnect(fn) { server.reconnect = fn; },
    webConnectionState: () => ({ open: server.open, epoch: 1 }),
    assetList: async () => ({ assets: [{ asset_id: 'dashboard-catalog', content_type: 'dashboard-catalog', stream_id: 'fixture:owner' }] }),
    assetGet: async () => {
      server.reads += 1;
      const body = server.body();
      if (server.hold) await server.hold;
      return { ok: true, asset: { body } };
    },
  };
  const board = { mounts: [], targets: [], unmounts: [], asks: 0, updates: [], answer: async () => ({ value: board.asks }), ...board0 };
  const append = window.document.head.appendChild.bind(window.document.head);
  window.document.head.appendChild = tag => {
    append(tag);
    const src = tag.getAttribute('src') || '', version = decodeURIComponent(src.split('/')[3] || '');
    queueMicrotask(() => {
      if (src.endsWith('/example-board.js')) window.DASHBOARDS.push({ id: 'example-board',
        mount(container, ctx) { board.mounts.push(version); board.targets.push([...ctx.target]); container.innerHTML = `<p>Board ${version}</p><input>`;
          if (board.broken) throw new Error('broken'); return { version }; },
        pollFn() { board.asks += 1; return board.answer(); },
        update(refs, value) { board.updates.push([refs.version, value]); },
        unmount(refs) { board.unmounts.push(refs.version); } });
      tag.onload?.();
    });
    return tag;
  };
  // Node's mock queues an interval again after its callback even if the callback cleared it, which a browser never does.
  const cleared = new Set();
  const timers = { setInterval: (fn, ms) => { const timer = setInterval(() => { if (!cleared.has(timer)) fn(); }, ms); return timer; },
    clearInterval: timer => { cleared.add(timer); clearInterval(timer); } };
  window.Function('require', fs.readFileSync(entry, 'utf8'))(id => {
    if (id === '../web_cc') return { installWebCc() {} };
    if (id.startsWith('@xterm/')) return { Terminal: Term, FitAddon: Addon, Unicode11Addon: Addon, WebglAddon: Addon };
    // The bundled loader reads the page's window; here the page is this jsdom window.
    if (id === '../dashboards/modeler-3d') {
      window.DashboardCatalogLoader = loaderApi;
      const loaded = { exports: {} };
      window.Function('module', fs.readFileSync(require.resolve('../renderer/dashboards/modeler-3d'), 'utf8'))(loaded);
      return loaded.exports;
    }
    if (id === './hosted_dashboards') return { ...hosted, createHostedDashboards: options => hosted.createHostedDashboards(
      { ...options, timers, loader: loaderApi.createLoader({ root: window, cc: window.cc, storage: null }) }) };
    return entryRequire(id);
  });
  await flush();
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  let now = Date.now(), hidden = false;
  window.Date.now = () => now;
  Object.defineProperty(window.document, 'hidden', { get: () => hidden });
  const $ = css => window.document.querySelector(css);
  const openMenu = async () => { $('.rail [aria-label="Dashboards"]').click(); await flush(); };
  // A chat link to a board, as the transcript draws it.
  const follow = async slot => {
    const link = window.document.createElement('button');
    link.dataset.nextDashboardLink = slot;
    $('[data-pane=assistant] .thread > *').append(link);
    link.click();
    await flush();
  };
  await openMenu();
  const choose = async name => { [...window.document.querySelectorAll('.dashboard-choice')].find(row => row.textContent === name).click(); await flush(); };
  await choose('Example Board');
  assert.deepEqual(board.mounts, [V1]);
  return { $, window, server, board, openMenu, choose, follow,
    text: () => $('.hosted-body').textContent, notice: () => $('.hosted-notice').textContent, closed: () => $('.hosted-dashboard').hidden,
    close: async () => { $('.hosted-head [aria-label="Close dashboard"]').click(); await flush(); },
    show: async visible => { hidden = !visible; window.document.dispatchEvent(new window.Event('visibilitychange')); await flush(); },
    touch: () => $('.hosted-body p').dispatchEvent(new window.Event('pointerdown', { bubbles: true })),
    type: text => { const field = $('.hosted-body input'); field.value = text;
      field.dispatchEvent(new window.InputEvent('input', { bubbles: true, composed: true, inputType: 'insertText' })); return field; },
    publish: async frame => { server.frames.forEach(fn => fn({ type: 'asset.update', session_key: { stream_id: 'fixture:owner' },
      asset_id: 'dashboard-catalog', spec_id: SPEC, ...frame })); await flush(); },
    pass: async ms => { now += ms; t.mock.timers.tick(ms); await flush(); },
    style: version => $(`link[data-catalog-version="${version}"]`) };
}

test('a browser reconnect after mapping removal restores the shared dashboard list', async t => {
  const { server, window, openMenu } = await openBoard(t);
  const choices = () => [...window.document.querySelectorAll('.dashboard-choice')].map(row => row.textContent);
  await openMenu();
  const shared = choices();
  assert.ok(shared.includes('Design') && shared.includes('Example Board'));
  for (const fn of server.frames) fn({ type: 'dashboard.visibility.changed', boards_revision: 7, hidden_boards: ['design'] });
  await flush();
  assert.deepEqual(choices(), shared.filter(name => name !== 'Design'));

  // The browser missed the daemon reconnect. The new host snapshot has no selection.
  server.open = false;
  server.disconnect({ epoch: 1 });
  window.cc.webConnectionState = () => ({ open: server.open, epoch: 2 });
  const snapshot = window.cc.getChatStreamState;
  let received = false;
  window.cc.getChatStreamState = async () => {
    const current = await snapshot();
    assert.equal(current.dashboard_visibility, undefined);
    received = true;
    return current;
  };
  server.open = true;
  server.reconnect({ epoch: 2 });
  await flush();
  assert.equal(received, true);
  assert.deepEqual(choices(), shared, 'the prior connection cannot hide Design after rollback');
});

test('an open board is asked at once and then at the rate its catalog names', async t => {
  const page = await openBoard(t);
  assert.equal(page.board.asks, 1, 'the first data');
  await page.pass(INTERVAL);
  await page.pass(INTERVAL);
  assert.equal(page.board.asks, 3);
  assert.deepEqual(page.board.updates.map(([, reply]) => reply.value), [1, 2, 3]);
});

test('an open board runs the new version once the page reads a changed catalog', async t => {
  const page = await openBoard(t);
  page.server.version = V2;
  await page.openMenu();
  assert.deepEqual([page.board.mounts, page.board.unmounts], [[V1, V2], [V1]]);
  assert.equal(page.text(), `Board ${V2}`);
});

test('a published catalog reaches an open board without opening the menu', async t => {
  const page = await openBoard(t);
  page.server.version = V2;
  await page.publish();
  assert.equal(page.text(), `Board ${V2}`);
  assert.equal(page.board.asks, 2, 'the new version gets its first data at once');
  await page.pass(INTERVAL);
  assert.equal(page.board.asks, 3, 'only the mounted version is asked on');
  assert.equal(page.board.updates.at(-1)[0], V2);
});

test('the version on screen keeps its own stylesheet', async t => {
  const page = await openBoard(t);
  page.server.version = V2;
  await page.openMenu();
  assert.equal(page.style(page.board.mounts.at(-1)).disabled, false);
});

test('a slow answer never overlaps the next request, and one that never comes counts as failed after a minute', async t => {
  let answer;
  const page = await openBoard(t, { answer: () => new Promise(resolve => { answer = resolve; }) });
  await page.pass(INTERVAL * 3);
  assert.equal(page.board.asks, 1);
  answer({ value: 'slow' });
  await flush();
  assert.equal(page.board.updates.length, 1);
  await page.pass(INTERVAL - 1);
  assert.equal(page.board.asks, 1, 'the interval counts from the answer');
  await page.pass(1);
  assert.equal(page.board.asks, 2);
  const late = answer;
  await page.pass(60_000);
  assert.equal(page.notice(), '');
  await page.pass(INTERVAL);
  assert.equal(page.board.asks, 3, 'the board is asked again');
  late({ value: 'late' });
  await flush();
  assert.equal(page.board.updates.length, 1, 'the late answer is dropped');
  await page.pass(60_000);
  assert.equal(page.notice(), 'Board not updated: no answer');
});

test('a hidden page and a lost connection ask nothing; a missed turn is made up once on return', async t => {
  const page = await openBoard(t);
  await page.show(false);
  await page.show(true);
  assert.equal(page.board.asks, 1, 'no turn was missed');
  await page.show(false);
  await page.pass(INTERVAL);
  await page.pass(INTERVAL * 5);
  assert.equal(page.board.asks, 1);
  await page.show(true);
  assert.equal(page.board.asks, 2);
  page.server.open = false;
  page.server.disconnect({ epoch: 1 });
  await page.pass(INTERVAL * 5);
  await page.show(true);
  assert.equal(page.board.asks, 2);
  page.server.open = true;
  page.server.reconnect({ epoch: 2 });
  await flush();
  assert.equal(page.board.asks, 3);
  page.server.version = V2;
  page.server.reconnect({ epoch: 3 });
  await flush();
  assert.equal(page.text(), `Board ${V2}`, 'a version published while the connection was away');
});

test('a closed board is not asked and its late answer is dropped, also after it is opened again', async t => {
  let answer;
  const page = await openBoard(t, { answer: () => new Promise(resolve => { answer = resolve; }) });
  const late = answer;
  await page.close();
  await page.pass(60_000 + INTERVAL * 3);
  assert.equal(page.board.asks, 1);
  await page.openMenu();
  await page.choose('Example Board');
  late({ value: 'late' });
  await flush();
  assert.deepEqual([page.board.asks, page.board.updates.length], [2, 0]);
  answer({ value: 'own' });
  await flush();
  assert.deepEqual(page.board.updates.map(([, reply]) => reply.value), ['own']);
  await page.openMenu();
  await page.choose('Example Hosted');
  await page.pass(INTERVAL * 3);
  assert.equal(page.board.asks, 2, 'another board took the place');
});

test('a board that cannot start is tried again at its interval and never asked', async t => {
  const page = await openBoard(t, { broken: true });
  for (let turn = 0; turn < 3; turn += 1) await page.pass(INTERVAL);
  assert.equal(page.board.asks, 0);
  assert.equal(page.board.mounts.length, 4);
  assert.equal(page.text(), 'Board failed to load: broken');
  assert.equal(page.notice(), '');
});

test('a failed request keeps the board; the second in a row says so until the next good answer', async t => {
  const page = await openBoard(t), content = page.$('.hosted-body p'), good = page.board.answer;
  for (const [answer, line] of [[async () => ({ error: 'the source is offline' }), 'Board not updated: the source is offline'],
    [async () => { throw new Error('HTTP 503'); }, 'Board not updated.'], [async () => { throw new Error(''); }, 'Board not updated.'],
    [async () => ({ error: 'upstream_timeout' }), 'Board not updated.'], [async () => ({ error: 'many words '.repeat(9) }), 'Board not updated.'],
    [async () => ({ error: { code: 7 } }), 'Board not updated.'], [async () => null, 'Board not updated.']]) {
    const updates = page.board.updates.length;
    page.board.answer = answer;
    await page.pass(INTERVAL);
    assert.equal(page.notice(), '', 'one failure is not shown');
    await page.pass(INTERVAL);
    assert.equal(page.notice(), line);
    assert.equal(page.$('.hosted-body p'), content);
    assert.equal(page.board.updates.length, updates);
    page.board.answer = good;
    await page.pass(INTERVAL);
    assert.equal(page.notice(), '');
    assert.equal(page.board.updates.length, updates + 1);
  }
  page.board.answer = async () => ({ error: 'the source is offline' });
  await page.pass(INTERVAL);
  await page.pass(INTERVAL);
  await page.close();
  assert.equal(page.notice(), '', 'the line leaves with its board');
});

test('a request that fails after its board was closed says nothing over the next one', async t => {
  const page = await openBoard(t);
  let fail;
  page.board.answer = async () => ({ error: 'the source is offline' });
  await page.pass(INTERVAL);
  page.board.answer = () => new Promise(resolve => { fail = resolve; });
  await page.pass(INTERVAL);
  await page.openMenu();
  await page.choose('Example Hosted');
  fail({ error: 'the source is offline' });
  await flush();
  assert.equal(page.closed(), false);
  assert.equal(page.notice(), '');
});

test('a catalog that leaves the open board alone does not touch it; its name follows', async t => {
  const page = await openBoard(t);
  const next = catalog(V1);
  next.catalog_version = V2;
  next.boards[1].name = 'New name';
  next.boards[2].hosted.url = 'https://viewer.example.ts.net/other';
  page.server.body = () => JSON.stringify(next);
  await page.publish();
  assert.deepEqual([page.board.mounts, page.board.unmounts, page.board.asks], [[V1], [], 1]);
  assert.equal(page.$('.hosted-head h1').textContent, 'New name');
  assert.equal(page.style(V1).disabled, false);
});

test('only the push of this catalog is read, and one during a read is followed by another read', async t => {
  const page = await openBoard(t);
  await page.publish();
  const before = page.server.reads;
  page.server.version = V2;
  await page.publish({ asset_id: 'another-asset' });
  await page.publish({ spec_id: 'example__other' });
  await page.publish({ type: 'asset.comment' });
  assert.equal(page.server.reads, before);
  page.server.version = V1;
  let release;
  page.server.hold = new Promise(resolve => { release = resolve; });
  await page.publish();
  page.server.version = V2;
  await page.publish();
  await page.publish();
  page.server.hold = null;
  release();
  await flush();
  assert.equal(page.server.reads, before + 2);
  assert.equal(page.text(), `Board ${V2}`);
  await page.publish();
  assert.equal(page.server.reads, before + 3, 'one push is one read, also with a board open');
});

test('a board opened by a link stays with an unrelated catalog and keeps its target in a new version', async t => {
  const page = await openBoard(t);
  await page.follow('adapter:example-board/a/b');
  assert.deepEqual(page.board.targets, [[], ['a', 'b']]);
  const next = catalog(V1);
  next.catalog_version = V2;
  next.boards[1].name = 'New name';
  page.server.body = () => JSON.stringify(next);
  await page.publish();
  assert.deepEqual([page.closed(), page.board.mounts, page.$('.hosted-head h1').textContent], [false, [V1, V1], 'New name']);
  page.server.body = () => JSON.stringify(catalog(V2));
  await page.publish();
  assert.deepEqual([page.board.mounts, page.board.targets.at(-1)], [[V1, V1, V2], ['a', 'b']]);
});

test('a link to another target of the open board runs the version that was waiting, once', async t => {
  const page = await openBoard(t);
  page.type('half a sentence');
  page.server.version = V2;
  await page.publish();
  assert.deepEqual(page.board.mounts, [V1]);
  await page.follow('adapter:example-board/a');
  await page.pass(60_000);
  assert.deepEqual([page.board.mounts, page.board.targets.at(-1)], [[V1, V2], ['a']]);
});

test('a hosted view is loaded again only when its address changes', async t => {
  const page = await openBoard(t);
  await page.openMenu();
  await page.choose('Example Hosted');
  const shown = page.$('.hosted-body').firstChild;
  assert.ok(shown);
  page.server.version = V2;
  await page.publish();
  assert.equal(page.$('.hosted-body').firstChild, shown);
  const next = catalog(V2);
  next.boards[2].hosted.url = 'https://viewer.example.ts.net/other';
  page.server.body = () => JSON.stringify(next);
  await page.publish();
  assert.ok(page.$('.hosted-body').firstChild);
  assert.notEqual(page.$('.hosted-body').firstChild, shown);
});

const without = () => JSON.stringify({ ...catalog(V2), boards: [] });
const changes = [['a new version', () => JSON.stringify(catalog(V2))], ['a missing entry', without], ['a refused catalog', () => '{"schema_version": 1, "boards": [']];
for (const [name, body] of changes) {
  const settled = page => name === 'a new version' ? page.text() === `Board ${V2}` : page.closed();

  test(`${name} published while the board is in use waits for it, styled as before`, async t => {
    const page = await openBoard(t);
    const content = page.$('.hosted-body p');
    page.touch();
    const field = page.type('half a sentence');
    page.server.body = body;
    await page.publish();
    await page.pass(60_000);
    page.window.dispatchEvent(new page.window.Event('resize'));
    assert.equal(page.$('.hosted-body p'), content, 'typed text holds the board for as long as it stands');
    assert.equal(field.value, 'half a sentence');
    assert.equal(page.style(V1).disabled, false);
    assert.ok(page.board.asks > 1, 'it is still asked meanwhile');
    field.value = '';
    await page.pass(5_000);
    assert.ok(settled(page));
  });

  test(`${name} waits thirty seconds after the last touch`, async t => {
    const page = await openBoard(t);
    page.touch();
    page.server.body = body;
    await page.publish();
    for (let at = 5; at < 30; at += 5) { await page.pass(5_000); assert.equal(settled(page), false, `${at} s`); }
    await page.pass(5_000);
    assert.ok(settled(page));
  });

  if (name !== 'a new version') for (const menu of [true, false]) test(`${name} found by a read that waited for another one ${menu ? 'closes the board at once under the open menu' : 'waits without the menu'}`, async t => {
    const page = await openBoard(t), before = page.server.reads;
    page.type('half a sentence');
    let release;
    page.server.hold = new Promise(resolve => { release = resolve; });
    await page.publish();
    page.server.body = body;
    await page.publish();
    if (menu) await page.openMenu();
    page.server.hold = null;
    release();
    await flush();
    assert.equal(page.server.reads, before + 2);
    assert.equal(page.closed(), menu);
  });

  if (name !== 'a new version') test(`${name} found by opening the menu closes the board at once`, async t => {
    const page = await openBoard(t);
    page.type('half a sentence');
    page.server.body = body;
    await page.publish();
    assert.equal(page.closed(), false);
    await page.openMenu();
    assert.ok(page.closed());
  });
}

test('an unreachable catalog leaves the open board as it is', async t => {
  const page = await openBoard(t);
  page.server.body = () => { throw new Error('disconnected'); };
  await page.publish();
  assert.deepEqual([page.board.mounts, page.board.unmounts, page.closed()], [[V1], [], false]);
});
