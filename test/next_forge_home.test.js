'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { forgeHome, resolveForgeTarget } = require('../renderer/next/forge_catalog');
const { createForgeViewer } = require('../renderer/next/forge_viewer');

const model = (id, title, updated) => ({
  sheet: { id, title, updated },
  views: [{ id: 'front', picture_url: '/model-media/example' }, { id: 'back' }],
  published_at: '2025-01-30T00:00:00Z',
});
const project = (id, title, ...models) => ({ id, title, models });
const catalog = (...projects) => ({ schema: 'model-catalog.v1', projects });
const sample = catalog(
  project('oven', 'Oven', model('spacer', 'Spacer', '2025-01-01')),
  project('bench', 'Bench', model('clamp', 'Clamp', '2025-01-21'), model('spacer', 'Spacer', '2025-01-11')),
);

test('U1 Recent, project order, counts, filter and search', () => {
  const home = forgeHome(sample);
  const names = rows => rows.map(({ project, item }) => project.id + '/' + item.sheet.id);
  assert.deepEqual(names(home.content(null, '').recent), ['bench/clamp', 'bench/spacer', 'oven/spacer']);
  assert.deepEqual(home.content(null, '').projects.map(p => p.id), ['bench', 'oven']);
  assert.deepEqual(home.projectChoices('', { includeAll: true }), [
    { id: null, title: 'All projects', count: 3 },
    { id: 'bench', title: 'Bench', count: 2 },
    { id: 'oven', title: 'Oven', count: 1 },
  ]);
  assert.deepEqual(home.projectChoices('v', { includeAll: true }), [{ id: 'oven', title: 'Oven', count: 1 }]);
  assert.deepEqual(names(home.content(null, 'spacer').matches), ['bench/spacer', 'oven/spacer']);
  assert.deepEqual(names(home.content('oven', 'spacer').matches), ['oven/spacer']);
  assert.deepEqual(names(home.content(null, 'Bench').matches), ['bench/clamp', 'bench/spacer']);
  assert.equal(home.content('oven', 'clamp').matches.length, 0);
  assert.equal(home.content('vanished', '').project, undefined);
  assert.equal(home.content('vanished', '').matches.length, 3);
  assert.equal(forgeHome(catalog()).content(null, '').empty, true);
  const many = Array.from({ length: 10 }, (_, index) => model('m' + index, 'Model ' + index, '2025-01-01'));
  assert.deepEqual(forgeHome(catalog(project('test', 'Test', ...many))).content(null, '').recent.map(({ item }) => item.sheet.id),
    many.slice(0, 8).map(item => item.sheet.id));
});

function setup(t, data, { storageAvailable = true } = {}) {
  const { window } = new JSDOM('<main></main>', { url: 'http://example.test/next/forge' });
  if (!storageAvailable) Object.defineProperty(window, 'localStorage', {
    get() { throw new window.DOMException('Storage unavailable', 'SecurityError'); },
  });
  window.ResizeObserver = class { observe() {} disconnect() {} };
  const root = window.document.querySelector('main');
  Object.defineProperty(root, 'clientWidth', { value: 900 });
  const viewer = createForgeViewer(root, { fetch: async () => ({ ok: true, json: async () => data }) });
  t.after(() => { viewer.close(); window.close(); });
  return { root, viewer, setCatalog(next) { data = next; } };
}

test('U1 Home renders the recent row, project cards, empty state and clears changed dot after opening', async t => {
  const { root, viewer, setCatalog } = setup(t, sample);
  await viewer.open();
  assert.deepEqual([...root.querySelectorAll('.dash-home-recent [data-model]')].map(el => el.dataset.model), ['clamp', 'spacer', 'spacer']);
  assert.deepEqual([...root.querySelectorAll('[data-project]')].map(el => el.dataset.project), ['bench', 'oven']);
  const dots = () => [...root.querySelectorAll('.forge-home .dash-home-changed')].map(dot =>
    dot.closest('button').dataset.model ?? dot.closest('button').dataset.project);
  assert.deepEqual(dots(), []);
  const revised = structuredClone(sample);
  revised.projects[1].models[0].published_at = '2025-02-01T00:00:00Z';
  setCatalog(revised);
  root.querySelector('.forge-title').click();
  root.querySelector('.forge-menu-row').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(dots(), ['clamp', 'bench']);
  root.querySelector('[data-project=bench]').click();
  root.querySelector('[data-model=clamp]').click();
  root.querySelector('[aria-label=Back]').click();
  assert.equal(root.querySelector('.forge-filter span').textContent, 'Bench');
  assert.deepEqual(dots(), []);
  root.querySelector('.forge-filter').click();
  root.querySelector('.dash-project-choice').click();
  assert.deepEqual(dots(), []);

  const empty = setup(t, catalog());
  await empty.viewer.open();
  assert.equal(empty.root.querySelector('.forge-notice').textContent, 'No models yet.');
});

test('U1 re-entrant Home open retains changed marks when storage is unavailable', async t => {
  const { root, viewer, setCatalog } = setup(t, sample, { storageAvailable: false });
  const dots = () => root.querySelectorAll('.forge-home .dash-home-changed').length;
  await viewer.open();
  assert.equal(dots(), 0);

  const revised = structuredClone(sample);
  revised.projects[1].models[0].published_at = '2025-02-01T00:00:00Z';
  setCatalog(revised);
  await viewer.open();
  assert.equal(dots(), 2);
  root.querySelector('[data-model=clamp]').click();
  root.querySelector('[aria-label=Back]').click();
  assert.equal(dots(), 0);

  // Returning to a dashboard hidden by another pane reopens the same viewer.
  await viewer.open();
  assert.equal(dots(), 0);
});

test('U1/U2 project find starts at nine and switcher starts on the model project', async t => {
  for (const n of [8, 9]) {
    const projects = Array.from({ length: n }, (_, i) => project('p' + i, 'Project ' + i, model('one', 'Model ' + i, '2025-01-01')));
    const { root, viewer } = setup(t, catalog(...projects));
    await viewer.open();
    root.querySelector('.forge-filter').click();
    assert.equal(!!root.querySelector('.forge-project-find'), n === 9);
    assert.equal(root.querySelectorAll('.dash-project-choice').length, n + 1);
    root.querySelector('.forge-filter').click();
    root.querySelectorAll('[data-project]')[3].click();
    root.querySelector('[data-model]').click();
    root.querySelector('.forge-model-name').click();
    assert.equal(root.querySelector('.forge-switch-columns').children.length, 2);
    assert.match(root.querySelector('.dash-project-choice[aria-pressed=true]').textContent, /^Project 3/);
    assert.equal(root.querySelector('.forge-switch-models b').textContent, 'Model 3');
    assert.equal(!!root.querySelector('.forge-project-find'), n === 9);
    root.querySelector('.dash-project-choice').click();
    assert.equal(root.querySelector('.forge-switch-models b').textContent, 'Model 0');
  }
});

test('U5 missing view falls back to the first view and missing model displays Home', async t => {
  const { root, viewer } = setup(t, sample);
  assert.equal(resolveForgeTarget(sample, { project_id: 'bench', model_id: 'clamp', view_id: 'missing' }).index, 0);
  assert.equal(resolveForgeTarget(sample, { project_id: 'bench', model_id: 'missing' }), null);
  await viewer.open({ project_id: 'bench', model_id: 'missing' });
  assert.equal(root.querySelector('.forge-notice').textContent, 'This model is no longer available.');
});
