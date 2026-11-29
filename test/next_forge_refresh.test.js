'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createForgeViewer } = require('../renderer/next/forge_viewer');
const { sheet } = require('./fixtures/model_library.cjs');

const model = (revision, title = sheet.title) => ({
  sheet: { ...sheet, title }, revision, published_at: revision,
  views: [
    { ...sheet.views[0], mesh_url: '/model-media/front', picture_url: '/model-media/front-picture' },
    { ...sheet.views[0], id: 'back', title: 'Back', mesh_url: '/model-media/back' },
  ],
});
const config = models => ({ schema: 'model-catalog.v1', projects: models.length ? [{ ...sheet.project, models }] : [] });
const flush = () => new Promise(resolve => setImmediate(resolve));

function setup(t, respond) {
  const { window } = new JSDOM('<main></main>', { url: 'https://fixture.example.test' });
  const root = window.document.querySelector('main');
  const draws = [];
  const requests = [];
  const camera = { zoom: 2.5, turn: 10, tilt: 20, target: [1, 2, 3] };
  let poll;
  window.ResizeObserver = class { observe() {} disconnect() {} };
  window.setInterval = (callback, delay) => {
    assert.equal(delay, 10_000);
    poll = callback;
    return 1;
  };
  const viewer = createForgeViewer(root, {
    fetch: (url, options) => { requests.push([url, options]); return respond(url, options); },
    loadViewer: async () => ({ openModelViewer(canvas, options) {
      const draw = { options, changes: [] };
      draws.push(draw);
      return {
        dispose() {}, select() {}, gridStep: 20, snapshot: () => camera,
        restore: state => { draw.camera = state; }, setTheme: theme => draw.changes.push(theme),
      };
    } }),
  });
  t.after(() => { viewer.close(); window.close(); });
  return {
    root, viewer, draws, requests, camera,
    click: selector => root.querySelector(selector).click(),
    tick: async () => { poll(); await flush(); },
  };
}

function response(data, etag) {
  return { ok: true, headers: { get: () => etag }, json: async () => data };
}
const mesh = { ok: true, arrayBuffer: async () => new ArrayBuffer(0) };

test('U6 catalog refresh updates Home and pins an open model until Show, preserving the view and camera', async t => {
  let revision = '"one"';
  let data = config([model('one')]);
  const { root, viewer, draws, requests, camera, click, tick } = setup(t, async (url, options) =>
    url !== '/api/models' ? mesh : (options.headers['If-None-Match'] === revision
      ? { status: 304 } : response(data, revision)));
  await viewer.open();
  assert.equal(root.querySelector('[data-model] b').textContent, 'Test spacer');
  revision = '"two"';
  data = config([model('two', 'Second revision')]);
  await tick();
  assert.deepEqual(requests.at(-1)[1].headers, { 'If-None-Match': '"one"' });
  assert.equal(root.querySelector('[data-model] b').textContent, 'Second revision');
  click('[data-model]');
  click('[aria-label="Next view"]');
  await flush();
  assert.equal(draws.at(-1).options.view.id, 'back');

  revision = '"three"';
  data = config([model('three', 'Third revision')]);
  await tick();
  assert.equal(root.querySelector('.forge-details h1').textContent, 'Second revision');
  assert.equal(root.querySelector('.forge-version').hidden, false);
  click('.forge-version-show');
  await flush();
  assert.equal(root.querySelector('.forge-details h1').textContent, 'Third revision');
  assert.equal(root.querySelector('.forge-version').hidden, true);
  assert.equal(draws.at(-1).options.view.id, 'back');
  assert.deepEqual(draws.at(-1).camera, camera);
  await tick();
  assert.deepEqual(requests.at(-1)[1].headers, { 'If-None-Match': '"three"' });
  assert.equal(root.querySelector('.forge-version').hidden, true);
});

test('U1 vanished Home filter returns to All projects on refresh', async t => {
  let data = config([model('one')]);
  const { root, viewer, click, tick } = setup(t, async () => response(data));
  await viewer.open();
  click('[data-project=bench]');
  assert.equal(root.querySelector('.forge-filter span').textContent, 'Bench fixtures');
  data = config([]);
  await tick();
  assert.equal(root.querySelector('.forge-filter span').textContent, 'All projects');
  assert.equal(root.querySelector('.forge-notice').textContent, 'No models yet.');
});

test('U6 first load and failed mesh each offer an independent retry', async t => {
  let catalogAttempts = 0, meshAttempts = 0;
  const { root, viewer, click } = setup(t, async url => {
    if (url === '/api/models') return ++catalogAttempts === 1 ? { ok: false } : response(config([model('one')]));
    return ++meshAttempts === 1 ? { ok: false } : mesh;
  });
  await viewer.open({ project_id: 'bench', model_id: sheet.id });
  assert.equal(root.querySelector('.forge-notice').textContent, 'Forge did not load');
  click('.forge-home .forge-retry');
  await flush();
  assert.equal(root.querySelector('.forge-model').dataset.mesh, 'error');
  assert.equal(root.querySelector('.forge-mesh-error p').textContent, 'This model did not load');
  assert.equal(root.querySelector('.forge-picture').hidden, false);
  click('.forge-mesh-error .forge-retry');
  await flush();
  assert.equal(root.querySelector('.forge-model').dataset.mesh, 'ready');
  assert.equal(root.querySelector('.forge-picture').hidden, true);
});

test('U10 model receives theme tokens when drawn and when the theme changes', async t => {
  const { root, viewer, draws } = setup(t, async url =>
    url === '/api/models' ? response(config([model('one')])) : mesh);
  const set = (theme, values) => {
    const tokens = {};
    ['background', 'grid', 'outline', 'edge'].forEach((key, index) => {
      tokens[key] = values[index];
      root.querySelector('.forge-model').style.setProperty('--forge-view-' + key, values[index]);
    });
    root.ownerDocument.documentElement.dataset.theme = theme;
    return tokens;
  };
  const target = { project_id: 'bench', model_id: sheet.id };
  const dark = set('dark', ['#112233', '#223344', '#334455', '#445566']);
  await viewer.open(target);
  await flush();
  assert.deepEqual(draws[0].options.theme, dark);
  const light = set('light', ['#abcdef', '#bcdefa', '#cdefab', '#defabc']);
  await flush();
  const cosmic = set('cosmic', ['#334455', '#445566', '#556677', '#667788']);
  await flush();
  assert.deepEqual(draws[0].changes, [light, cosmic]);
});
