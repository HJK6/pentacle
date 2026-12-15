'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const { createDesignViewer } = require('../renderer/next/design_viewer');

const wide = { w: 1440, h: 900 };
const tall = { w: 390, h: 844 };

// Projects are [id, title, designs]; a design is [id, minute, shape], where shape
// is 'wide', 'phone' or 'none' (no screens). Larger minutes are newer.
function library(projects) {
  return {
    schema: 'design-catalog.v1',
    projects: projects.map(([id, title, designs]) => ({
      id, title, revision_id: 'r1',
      manifest: {
        views: designs.map(([design]) => ({ id: design + '-view', title: design, screenshots: [{ path: design + '.png' }] })),
      },
      designs: designs.map(([design, minute, shape = 'wide']) => ({
        id: design, title: design.replace(/-/g, ' '),
        changed_at: '2026-12-01T10:' + String(minute).padStart(2, '0') + ':00Z',
        nodes: shape === 'none' ? [] : [{ type: 'screen', view: design + '-view', x: 0, y: 0, ...(shape === 'phone' ? tall : wide) }],
      })),
    })),
  };
}

function numbered(count) {
  return library(Array.from({ length: count }, (_, index) => {
    const id = 'p' + String(index).padStart(2, '0');
    return [id, 'Project ' + String(index).padStart(2, '0'), [[id + '-a', index]]];
  }));
}

const sample = () => library([
  ['zeta', 'Zeta', [['zeta-old', 1], ['zeta-new', 30]]],
  ['alpha', 'Alpha', [['alpha-one', 10], ['alpha-two', 20, 'phone'], ['alpha-three', 25, 'phone'], ['alpha-blank', 40, 'none']]],
  ['mid', 'Mid', [['mid-one', 5]]],
  ['moving', 'Moving', []],
]);

function setup(t, { width = 900, innerWidth = 1280, embedded = false } = {}) {
  const dom = new JSDOM('<main id="app"></main>', { url: 'http://example.test/next/design' });
  const { window } = dom;
  Object.defineProperty(window, 'innerWidth', { value: innerWidth, configurable: true });
  const root = window.document.getElementById('app');
  Object.defineProperties(window.HTMLElement.prototype, {
    clientWidth: { get: () => width },
    clientHeight: { get: () => 600 },
  });
  const handled = [], queue = [];
  const fetch = async url => {
    if (url !== '/api/designs') return Response.json({ document: '<p>Live sample</p>' });
    return queue.shift();
  };
  const viewer = createDesignViewer(root, { embedded, fetch, onNavigate: entry => handled.push(entry) });
  t.after(() => { viewer.close(); window.close(); });
  const $ = selector => root.querySelector(selector);
  const $$ = selector => [...root.querySelectorAll(selector)];
  const keys = [];
  window.document.addEventListener('keydown', event => keys.push(viewer.handleKey(event)));
  return {
    window, root, viewer, handled, $, $$,
    serve: body => queue.push(Response.json(body, { headers: { ETag: '"' + queue.length + Math.random() + '"' } })),
    async load(body, target) { this.serve(body); await viewer.open(target); },
    async reload(body) { this.serve(body); await viewer.refresh(); },
    escape(target = window.document.body) {
      target.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      return keys.at(-1);
    },
    type(input, value) {
      input.value = value;
      input.dispatchEvent(new window.Event('input', { bubbles: true }));
    },
    choices: () => $$('.design-pick .dash-project-choice').map(row => [row.firstChild.textContent, row.querySelector('small').textContent]),
    tiles: (scope = '.design-home') => $$(scope + ' .design-tile').map(tile => tile.title),
    choose(title) { $('.design-pick .dash-project-choice[title="' + title + '"]').click(); },
  };
}

test('U1 the project filter lists every project with counts and narrows Home without changing the address', async t => {
  const ui = setup(t);
  await ui.load(sample());
  const filter = ui.$('.design-home-bar .design-filter');
  assert.equal(filter.textContent, 'All projects');
  assert.equal(ui.$('.design-pick').hidden, true);
  filter.click();
  assert.equal(filter.getAttribute('aria-expanded'), 'true');
  assert.equal(ui.$('.design-pick').hidden, false);
  assert.deepEqual(ui.choices(), [['All projects', '7'], ['Alpha', '4'], ['Mid', '1'], ['Zeta', '2']]);
  assert.equal(ui.$('.design-pick .dash-project-choice[title="All projects"]').getAttribute('aria-pressed'), 'true');
  assert.equal(ui.$('.design-project-find'), null, 'no find field at eight projects or fewer');

  const navigations = ui.handled.length;
  ui.type(ui.$('.design-search'), 'zeta');
  ui.$('.design-home').scrollTop = 120;
  filter.click();
  assert.equal(ui.$('.design-pick').hidden, true, 'the filter toggles its list');
  filter.click();
  ui.choose('Alpha');
  assert.equal(filter.textContent, 'Alpha');
  assert.equal(ui.$('.design-pick').hidden, true);
  assert.equal(filter.getAttribute('aria-expanded'), 'false');
  assert.equal(ui.$('.design-search').value, '', 'choosing clears search');
  assert.equal(ui.$('.design-home').scrollTop, 0, 'choosing returns to the top');
  assert.deepEqual(ui.tiles(), ['alpha blank', 'alpha three', 'alpha two', 'alpha one']);
  assert.equal(ui.$$('.design-project-title').length, 0);
  assert.equal(ui.handled.length, navigations, 'the address does not change with the filter');
  filter.click();
  assert.equal(ui.$('.design-pick .dash-project-choice[title="Alpha"]').getAttribute('aria-pressed'), 'true');
});

test('U1 the find field appears at nine projects, is focused except at phone width, and narrows the list', async t => {
  const eight = setup(t);
  await eight.load(numbered(8));
  eight.$('.design-filter').click();
  assert.equal(eight.$('.design-project-find'), null);

  const nine = setup(t);
  await nine.load(numbered(9));
  nine.$('.design-filter').click();
  const find = nine.$('.design-pick .design-project-find');
  assert.equal(find.placeholder, 'Find a project');
  assert.equal(nine.window.document.activeElement, find);
  assert.equal(nine.choices().length, 10);
  nine.type(find, '08');
  assert.deepEqual(nine.choices(), [['Project 08', '1']]);
  nine.$('.design-pick .dash-project-choice').click();
  assert.equal(nine.$('.design-filter').textContent, 'Project 08');

  const phone = setup(t, { embedded: true });
  await phone.load(numbered(9));
  phone.$('.design-filter').click();
  assert.ok(phone.$('.design-project-find'));
  assert.notEqual(phone.window.document.activeElement, phone.$('.design-project-find'));
});

test('U2 the unfiltered home shows one row of recent designs, then a card per project', async t => {
  const ui = setup(t, { width: 2400 });
  const catalog = sample();
  catalog.projects.push(...library([
    ['extra', 'Extra', [['extra-a', 2], ['extra-b', 3], ['extra-c', 4]]],
  ]).projects);
  await ui.load(catalog);
  assert.deepEqual(ui.$$('.design-home .design-project-title').map(heading => heading.textContent), ['Recent', 'Projects']);
  assert.deepEqual(ui.tiles('.design-recent'),
    ['alpha blank', 'zeta new', 'alpha three', 'alpha two', 'alpha one', 'mid one', 'extra c', 'extra b'], 'the eight newest');
  assert.match(ui.$('.design-recent .design-tile .design-tile-meta').textContent, /^Alpha · /);
  assert.ok(ui.$('.design-recent .design-tile .design-unread'), 'a recent item keeps the design tile and its dot');

  const cards = ui.$$('.design-projects .dash-home-tile');
  assert.deepEqual(cards.map(card => card.title), ['Alpha', 'Zeta', 'Mid', 'Extra'], 'newest project first, empty project skipped');
  const [alpha, zeta, mid] = cards;
  assert.match(alpha.querySelector('small').textContent, /^4 designs · /);
  assert.match(mid.querySelector('small').textContent, /^1 design · /);
  const pictures = card => [...card.querySelectorAll('.dash-home-pictures img')].map(img => img.getAttribute('src').split('/').pop());
  assert.deepEqual(pictures(alpha), ['alpha-three.png', 'alpha-two.png', 'alpha-one.png'], 'three phone screens, skipping a design without screens');
  assert.ok(alpha.querySelector('.dash-home-pictures').classList.contains('is-phone'));
  assert.deepEqual(pictures(zeta), ['zeta-new.png', 'zeta-old.png'], 'two wide screens');
  assert.ok(alpha.querySelector('.dash-home-changed'));

  for (const tile of ui.$$('.design-projects .dash-home-tile')) assert.equal(tile.classList.contains('design-tile'), false);
  ui.$('.design-recent .design-tile[title="mid one"]').click();
  ui.$('.design-bar [aria-label="Back"]').click();
  assert.equal(ui.$('.design-projects .dash-home-tile[title="Mid"] .dash-home-changed'), null, 'opening its only design clears the dot');

  ui.$('.design-projects .dash-home-tile[title="Zeta"]').click();
  assert.equal(ui.$('.design-filter').textContent, 'Zeta');
  assert.deepEqual(ui.tiles(), ['zeta new', 'zeta old']);
  assert.equal(ui.$('.design-recent'), null);
});

test('U2 the recent row keeps one row and takes the tiles it wraps out of the tab order', async t => {
  const ui = setup(t, { width: 900 });
  await ui.load(sample());
  const tiles = ui.$$('.design-recent .design-tile');
  assert.equal(tiles.length, 7, 'every design up to eight; the style cuts the row');
  tiles.forEach((tile, index) => Object.defineProperty(tile, 'offsetTop', { value: index < 3 ? 0 : 300 }));
  ui.window.dispatchEvent(new ui.window.Event('resize'));
  assert.deepEqual(tiles.map(tile => [tile.tabIndex, tile.hasAttribute('aria-hidden')]),
    [[0, false], [0, false], [0, false], [-1, true], [-1, true], [-1, true], [-1, true]]);
});

test('U3 search matches inside the filter or across everything and names the project in mixed results', async t => {
  const ui = setup(t, { width: 900 });
  await ui.load(sample());
  const search = ui.$('.design-search');
  assert.equal(search.hidden, false);
  ui.type(search, 'one');
  assert.deepEqual(ui.tiles(), ['alpha one', 'mid one']);
  assert.equal(ui.$$('.design-project-title').length, 0, 'no Recent or Projects heading while searching');
  assert.equal(ui.$('.design-projects'), null);
  assert.deepEqual(ui.$$('.design-tile-meta').map(meta => meta.textContent.split(' · ')[0]), ['Alpha', 'Mid']);
  ui.type(search, 'zeta');
  assert.deepEqual(ui.tiles(), ['zeta new', 'zeta old'], 'project title matches');
  ui.$('.design-filter').click();
  ui.choose('Alpha');
  ui.type(search, 'one');
  assert.deepEqual(ui.tiles(), ['alpha one']);
  assert.match(ui.$('.design-tile-meta').textContent, /^1 screen/);
  ui.type(search, 'nothing here');
  assert.equal(ui.$('.design-empty').textContent, 'Nothing matches “nothing here”.');
});

test('U3 below 860 px a search button swaps the bar for the field, and closing clears it', async t => {
  const ui = setup(t, { width: 700 });
  await ui.load(sample());
  const search = ui.$('.design-search');
  const open = ui.$('.design-bar button[aria-label="Search"]');
  const close = ui.$('.design-bar button[aria-label="Close search"]');
  assert.equal(search.hidden, true);
  assert.equal(open.hidden, false);
  assert.equal(close.hidden, true);
  open.click();
  assert.equal(search.hidden, false);
  assert.equal(ui.window.document.activeElement, search);
  assert.equal(ui.$('.design-title').hidden, true);
  assert.equal(ui.$('.design-filter').hidden, true);
  assert.equal(open.hidden, true);
  assert.equal(close.hidden, false);
  ui.type(search, 'mid');
  assert.deepEqual(ui.tiles(), ['mid one']);
  close.click();
  assert.equal(search.value, '');
  assert.equal(search.hidden, true);
  assert.equal(ui.$('.design-title').hidden, false);
  assert.deepEqual(ui.$$('.design-project-title').map(heading => heading.textContent), ['Recent', 'Projects']);

  const embedded = setup(t, { width: 390, embedded: true });
  await embedded.load(sample());
  assert.equal(embedded.$('.design-search').hidden, true);
  embedded.$('.design-bar button[aria-label="Search"]').click();
  embedded.type(embedded.$('.design-search'), 'zeta');
  assert.deepEqual(embedded.tiles(), ['zeta new', 'zeta old']);
});

test('U4 leaving a board keeps the filter, and the project name on a board sets it', async t => {
  const ui = setup(t);
  await ui.load(sample());
  ui.$('.design-filter').click();
  ui.choose('Zeta');
  ui.$('.design-tile[title="zeta new"]').click();
  ui.$('.design-bar [aria-label="Back"]').click();
  assert.equal(ui.$('.design-filter').textContent, 'Zeta', 'Back keeps the filter');

  ui.$('.design-tile[title="zeta new"]').click();
  for (let presses = 0; presses < 3 && !ui.$('.design-board').hidden; presses++) assert.equal(ui.escape(ui.$('.design-stage')), true);
  assert.equal(ui.$('.design-board').hidden, true);
  assert.equal(ui.$('.design-filter').textContent, 'Zeta', 'Escape from a board keeps the filter');

  ui.$('.design-tile[title="zeta old"]').click();
  const without = sample();
  without.projects[0].designs.shift();
  without.projects[0].revision_id = 'r2';
  await ui.reload(without);
  ui.$('[aria-label="Show new version"]').click();
  assert.equal(ui.$('.design-board').hidden, true);
  assert.match(ui.$('.design-notice').textContent, /no longer available/);
  assert.equal(ui.$('.design-filter').textContent, 'Zeta', 'a vanished design keeps the filter');

  ui.$('.design-filter').click();
  ui.choose('All projects');
  assert.equal(ui.$('.design-filter').textContent, 'All projects');
  ui.$('.design-recent .design-tile[title="zeta new"]').click();
  ui.$('.design-project-crumb').click();
  assert.equal(ui.$('.design-filter').textContent, 'Zeta', 'the project name sets the filter');
});

test('U4 Escape on Home closes the list, then clears filter and search, then is left unhandled', async t => {
  const ui = setup(t);
  await ui.load(numbered(9));
  ui.$('.design-filter').click();
  ui.choose('Project 03');
  ui.type(ui.$('.design-search'), 'project');
  ui.$('.design-filter').click();
  const find = ui.$('.design-project-find');
  assert.equal(ui.escape(find), true, 'Escape from the find field closes the list');
  assert.equal(ui.$('.design-pick').hidden, true);
  assert.equal(ui.$('.design-filter').textContent, 'Project 03');
  ui.$('.design-title').click();
  assert.equal(ui.escape(), true);
  assert.equal(ui.$('.design-menu').hidden, true, 'Escape closes the menu');
  assert.equal(ui.escape(), true);
  assert.equal(ui.$('.design-filter').textContent, 'All projects');
  assert.equal(ui.$('.design-search').value, '');
  assert.equal(ui.escape(), false, 'nothing to do leaves Escape to the page');
});

test('U4 a filter whose project vanished falls back to All projects', async t => {
  const ui = setup(t);
  await ui.load(sample());
  ui.$('.design-filter').click();
  ui.choose('Mid');
  const without = sample();
  without.projects.splice(2, 1);
  await ui.reload(without);
  assert.equal(ui.$('.design-filter').textContent, 'All projects');
  assert.deepEqual(ui.$$('.design-project-title').map(heading => heading.textContent), ['Recent', 'Projects']);
});

test('U5 Home builds no row of project tabs', async t => {
  const ui = setup(t);
  await ui.load(sample());
  assert.equal(ui.$('.design-tabs'), null);
  assert.equal(ui.$$('.design-home-bar > :not(.design-title, .design-filter, .design-search, .design-search-toggle, .design-menu, .design-pick)').length, 0);
});
