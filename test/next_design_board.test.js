'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const {
  arrowGeometry, boardBounds, fitBoard, fitScreen, getDesignTarget,
  keepScreenLabel, stepScreen, zoomCamera,
} = require('../renderer/next/design_board');

const screen = (view, x, y, w = 390, h = 844) => ({ type: 'screen', view, x, y, w, h });
const home = screen('home', 0, 0);
const detail = screen('detail', 850, 0);
const done = screen('done', 850, 1200);

test('Design camera fits labeled bounds, zooms about its pointer and clamps to the board limits', () => {
  const nodes = [home, detail, done, { type: 'section', x: -70, y: -90, w: 1380, h: 2200 }];
  const viewport = { width: 700, height: 780 };
  assert.deepEqual(boardBounds(nodes), { x: -70, y: -90, w: 1380, h: 2200 });
  const fit = fitBoard(nodes, viewport, false);
  assert.ok(fit.z > 0 && fit.z < 0.4);
  const anchor = { x: 280, y: 350 };
  const zoom = zoomCamera(fit, 1.4, anchor, fit.z);
  assert.ok(Math.abs((anchor.x - zoom.x) / zoom.z - (anchor.x - fit.x) / fit.z) < 1e-8);
  assert.ok(Math.abs((anchor.y - zoom.y) / zoom.z - (anchor.y - fit.y) / fit.z) < 1e-8);
  assert.equal(zoomCamera(fit, 0.001, anchor, fit.z).z, fit.z / 2);
  assert.equal(zoomCamera(fit, 100, anchor, fit.z).z, 2.5);
  assert.ok(fitScreen(home, viewport, true).z > fit.z);
  assert.equal(keepScreenLabel(390, 0.2, true), false);
  assert.equal(keepScreenLabel(390, 0.21, true), true);
  assert.equal(keepScreenLabel(390, 0.02, false), true);
});

test('Design steps through author order in either direction and stops at each end', () => {
  const steps = [detail, home, done];
  assert.equal(stepScreen(steps, null, 1), detail);
  assert.equal(stepScreen(steps, null, -1), done);
  assert.equal(stepScreen(steps, 'home', 1), done);
  assert.equal(stepScreen(steps, 'home', -1), detail);
  assert.equal(stepScreen(steps, 'done', 1), null);
  assert.equal(stepScreen(steps, 'detail', -1), null);
  assert.equal(stepScreen([], null, 1), null);
});

test('arrows point between screen edges and their labels disappear when zoom leaves insufficient room', () => {
  const right = arrowGeometry(home, detail);
  assert.ok(right.start.x > home.w);
  assert.ok(right.end.x < detail.x);
  assert.ok(right.start.y === right.end.y);
  assert.match(right.d, /^M.+ C/);
  assert.ok(right.length > 100);
  assert.ok(right.length * 0.1 < 62);
  assert.ok(right.length * 0.6 > 62);

  const down = arrowGeometry(detail, done);
  assert.ok(down.start.y > detail.h && down.end.y < done.y);
  const moved = arrowGeometry(home, { ...detail, x: 1000, y: 250 });
  assert.notEqual(moved.d, right.d);
});

test('Design addresses resolve current boards, missing screens and missing designs independently', () => {
  const design = { id: 'journey', nodes: [home, detail] };
  const project = { id: 'fixture', designs: [design] };
  const target = { project_id: project.id, design_id: design.id };
  assert.deepEqual(getDesignTarget([project], target), { project, design, screen: null, missing: false });
  assert.equal(getDesignTarget([project], { ...target, view_id: 'detail' }).screen, detail);
  assert.equal(getDesignTarget([project], { ...target, view_id: 'missing' }).screen, null);
  assert.equal(getDesignTarget([project], { ...target, design_id: 'missing' }).missing, true);
  assert.deepEqual(getDesignTarget([project], null), { project: null, design: null, screen: null, missing: false });
});

const { JSDOM } = require('jsdom');
const { mountDesignCanvas } = require('../renderer/next/design_canvas');

// Forty web screens in rows of four, as a board lays out loose frames.
function largeBoard({ hashes = true, bare = [] } = {}) {
  const hex = (kind, id) => (kind + id).padEnd(64, '0').replace(/[^a-f0-9]/g, 'a');
  const views = [], nodes = [];
  for (let i = 0; i < 40; i++) {
    const id = 's' + i;
    views.push({
      id, title: id, prototype: true,
      screenshots: [{ path: `screenshots/${id}.png`, ...(hashes ? { sha256: hex('b', id) } : {}) }],
      thumbnail: hashes && !bare.includes(id) ? { path: `thumbnails/${id}.webp`, width: 640, height: 400, sha256: hex('c', id) } : null,
      ...(hashes ? { document_sha256: hex('d', id) } : {}),
    });
    nodes.push({ type: 'screen', view: id, title: id, x: (i % 4) * 1600, y: Math.floor(i / 4) * 1220, w: 1440, h: 900 });
  }
  return { project: { id: 'web', revision_id: 'f'.repeat(64), manifest: { views } }, design: { id: 'web', nodes } };
}
function board(t, options = {}) {
  const dom = new JSDOM('<main id="app"></main>', { url: 'http://example.test/next/design' });
  const { window } = dom, log = [];
  Object.defineProperties(window.HTMLElement.prototype, { clientWidth: { get: () => 1440 }, clientHeight: { get: () => 900 } });
  Object.defineProperty(window.HTMLImageElement.prototype, 'src', {
    get() { return this.getAttribute('src'); },
    set(value) { log.push(value); this.setAttribute('src', value); },
  });
  const { project, design } = largeBoard(options);
  const fetch = async url => { log.push(url); return Response.json({ document: '<p>live</p>' }); };
  const canvas = mountDesignCanvas(window.document.getElementById('app'), { project, design, phone: () => false, fetch, onBack() {}, ...options.mount });
  t.after(() => { canvas.destroy(); window.close(); });
  const pictures = id => [...window.document.querySelectorAll(`[data-view="${id}"] img`)].map(img => img.getAttribute('src'));
  const loadCurrent = id => window.document.querySelector(`[data-view="${id}"] .design-still-full`).dispatchEvent(new window.Event('load'));
  return { window, canvas, log, pictures, loadCurrent };
}
const media = (kind, id, ext) => `/design-media/web/sha256/${(kind + id).padEnd(64, '0').replace(/[^a-f0-9]/g, 'a')}.${ext}`;

test('a screen opened from its address asks for its picture and document first, then thumbnails of the screens near it only', async t => {
  const b = board(t, { mount: { screenId: 's5' } });
  const documentUrl = '/api/designs/web/sha256/' + 'ds5'.padEnd(64, '0').replace(/[^a-f0-9]/g, 'a');
  assert.deepEqual(b.log, [media('b', 's5', 'png'), media('c', 's5', 'webp'), documentUrl], 'nothing out of view before the screen and its document');
  await new Promise(setImmediate);
  assert.equal(b.log.length, 3, 'out-of-view thumbnails wait for the screen’s picture');
  b.loadCurrent('s5');
  const after = b.log.slice(3);
  assert.ok(after.length > 0 && after.every(url => /\.webp$/.test(url)), 'then only thumbnails');
  for (const id of ['s1', 's4', 's6', 's9']) assert.deepEqual(b.pictures(id), [media('c', id, 'webp')], id + ' is within a viewport');
  for (const id of ['s3', 's13', 's20', 's39']) assert.deepEqual(b.pictures(id), [], id + ' is further than a viewport');
});

test('a screen zoomed past its thumbnail gets its full picture and keeps it; a view without a thumbnail uses its picture', t => {
  const b = board(t, { bare: ['s17'] });
  assert.deepEqual(b.log.filter(url => url.endsWith('.png')), [media('b', 's17', 'png')], 'the whole board is drawn from thumbnails');
  b.canvas.selectScreen('s10');
  b.canvas.handleKey('0');
  for (let i = 0; i < 12 && !b.pictures('s9').some(url => url.endsWith('.png')); i++) b.canvas.handleKey('+');
  const sharp = ['s9', 's10'].filter(id => b.pictures(id).includes(media('b', id, 'png')));
  assert.ok(sharp.length > 0, 'a visible screen drawn wider than 640 px has its picture');
  b.canvas.handleKey('0');
  for (const id of sharp) assert.ok(b.pictures(id).includes(media('b', id, 'png')), id + ' keeps it');
  assert.deepEqual(b.pictures('s17'), [media('b', 's17', 'png')]);
});

test('a listing without hashes uses revision addresses', async t => {
  const b = board(t, { hashes: false, mount: { screenId: 's0' } });
  const revision = 'f'.repeat(64);
  assert.deepEqual(b.log, [`/design-media/web/${revision}/screenshots/s0.png`, `/api/designs/web/${revision}/s0`]);
});
