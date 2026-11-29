'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createForgeViewer } = require('../renderer/next/forge_viewer');
const { placeForgeLabel } = require('../renderer/next/forge_label');
const { sheet } = require('./fixtures/model_library.cjs');

test('U3 label uses right, left, below, above and corner, in that order', () => {
  const viewport = { width: 500, height: 500 };
  const label = { width: 100, height: 75 };
  const cases = [
    [{ left: 200, right: 250, top: 210, bottom: 260 }, { left: 268, top: 209 }],
    [{ left: 200, right: 450, top: 210, bottom: 260 }, { left: 82, top: 209 }],
    [{ left: 50, right: 450, top: 210, bottom: 260 }, { left: 200, top: 278 }],
    [{ left: 50, right: 450, top: 210, bottom: 400 }, { left: 200, top: 117 }],
    [{ left: 50, right: 450, top: 20, bottom: 400 }, { left: 12, top: 12 }],
  ];
  for (const [box, expected] of cases) assert.deepEqual(placeForgeLabel(box, viewport, label), expected);
});

function setup(t, xr) {
  const { window } = new JSDOM('<main></main>', { url: 'https://fixture.example.test', pretendToBeVisual: true });
  window.ResizeObserver = class { observe() {} disconnect() {} };
  if (xr) Object.defineProperty(window.navigator, 'xr', { value: xr });
  const root = window.document.querySelector('main');
  const calls = [];
  let drawOptions;
  const core = {
    gridStep: 20, dispose() {}, resize() {}, setTheme() {},
    select: (...args) => calls.push(['select', ...args]),
    explode: amount => calls.push(['explode', amount]),
    fit: () => calls.push(['fit']),
    hideParts: set => calls.push(['hide', ...set]),
    enterXR: xr => { calls.push(['xr', xr]); return Promise.resolve(); },
    projectedPartBox: () => null,
  };
  const model = {
    sheet, revision: 'r1', published_at: '2025-02-01T00:00:00Z',
    views: [sheet.views[0], { ...sheet.views[0], id: 'back', title: 'Back' }],
  };
  const viewer = createForgeViewer(root, {
    fetch: async url => url === '/api/models' ? {
      ok: true, json: async () => ({ schema: 'model-catalog.v1', projects: [{ ...sheet.project, models: [model] }] }),
    } : { ok: true, arrayBuffer: async () => new ArrayBuffer(0) },
    loadViewer: async () => ({ openModelViewer: (canvas, options) => { drawOptions = options; return core; } }),
  });
  t.after(() => { viewer.close(); window.close(); });
  const click = selector => root.querySelector(selector).click();
  const key = (key, extra = {}) => viewer.handleKey({ key, ...extra });
  return { root, viewer, click, key, calls, pick: hit => drawOptions.onPick(hit) };
}

const flush = () => new Promise(resolve => setImmediate(resolve));

test('U4 all model keys and Escape order', async t => {
  const { root, viewer, click, key, calls, pick } = setup(t);
  await viewer.open();
  click('[data-project=bench]');
  click('[data-model=spacer]');
  await flush();
  assert.equal(key('f'), true);
  assert.deepEqual(calls.at(-1), ['fit']);
  assert.equal(key('e'), true);
  assert.deepEqual(calls.at(-1), ['explode', 1]);
  const details = root.querySelector('.forge-details');
  assert.equal(key('i'), true);
  assert.equal(details.hidden, true);
  assert.equal(key('i'), true);
  assert.equal(details.hidden, false);
  assert.equal(key('f', { ctrlKey: true }), false);
  assert.equal(key('f', { target: root.querySelector('input') }), false);
  pick({ id: 'spacer', copy: 0 });
  assert.deepEqual(calls.at(-1), ['select', 'spacer', 0]);
  assert.equal(key('h'), true);
  assert.deepEqual(calls.at(-1), ['hide', 'spacer']);
  assert.equal(key('ArrowRight'), true);
  assert.match(root.querySelector('.forge-view-name').textContent, /Back2 \/ 2/);
  assert.equal(key('ArrowLeft'), true);
  assert.match(root.querySelector('.forge-view-name').textContent, /Front1 \/ 2/);
  await flush();
  pick({ id: 'spacer', copy: 0 });
  assert.equal(key('?'), true);
  assert.match(root.querySelector('.forge-controls').textContent, /Right-drag/);
  assert.equal(key('Escape'), true);
  assert.equal(root.querySelector('.forge-popup').hidden, true);
  assert.ok(root.querySelector('.forge-part-choice[aria-pressed=true]'));
  assert.equal(key('Escape'), true);
  assert.equal(root.querySelector('.forge-part-choice[aria-pressed=true]'), null);
  assert.equal(root.querySelector('.forge-model').hidden, false);
  assert.equal(key('Escape'), true);
  assert.equal(root.querySelector('.forge-model').hidden, true);
  assert.equal(root.querySelector('.forge-filter span').textContent, 'Bench fixtures');
  assert.equal(key('Escape'), true);
  assert.equal(root.querySelector('.forge-filter span').textContent, 'All projects');
  assert.equal(key('Escape'), false);
});

test('U8 headset action exists only after immersive support is reported', async t => {
  for (const supports of [true, false, undefined]) {
    const xr = supports === undefined ? null : { isSessionSupported: async mode => {
      assert.equal(mode, 'immersive-vr');
      return supports;
    } };
    const { root, viewer, click, calls } = setup(t, xr);
    await viewer.open({ project_id: 'bench', model_id: 'spacer' });
    await flush();
    click('.forge-model-bar [aria-label=Menu]');
    const action = [...root.querySelectorAll('.forge-menu-row')].find(row => row.textContent === 'View in headset');
    assert.equal(!!action, supports === true);
    if (action) {
      action.click();
      assert.deepEqual(calls.at(-1), ['xr', xr]);
    }
  }
});
